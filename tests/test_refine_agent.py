"""The refinement agent's brief, tools and run (scripted model; no LLM, no Desktop)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from t2pbi.graph import MigrationContext, migrate
from t2pbi.ingest import load_workbook
from t2pbi.llm import NoAnswerChat
from t2pbi.observe import Usage
from t2pbi.parse import parse_workbook
from t2pbi.refine import agent
from t2pbi.refine.agent import (
    build_round_brief,
    invalid_call_reply,
    make_tools,
    round_report,
    run_agent,
    where_json_breaks,
)
from t2pbi.refine.facts import tableau_facts
from t2pbi.refine.problems import Problem, ProblemSource
from t2pbi.refine.report_files import ReportFileError, ReportFiles

BOOK1 = Path(__file__).resolve().parents[1] / "samples" / "Book1" / "Book1.twb"
TOOLTIP = "Tooltip: Profit Ratio by City"
DASHBOARD = "Executive Overview"


@pytest.fixture(scope="module")
def book1_project(tmp_path_factory):
    out = tmp_path_factory.mktemp("book1")
    migrate(BOOK1, out, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    return out


@pytest.fixture(scope="module")
def workbook():
    return parse_workbook(load_workbook(BOOK1))


@pytest.fixture
def files(book1_project, tmp_path, workbook):
    shutil.copytree(book1_project, tmp_path, dirs_exist_ok=True)
    return ReportFiles(tmp_path)


def _tools(files, page=TOOLTIP, errors=()):
    return {t.name: t for t in make_tools(files, page, lambda: list(errors), lambda: "checked")}


def _retitled(text: str, title: str) -> dict:
    """A visual.json with its title replaced, as an agent sends it back: a JSON object."""

    data = json.loads(text)
    data["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] = f"'{title}'"
    return data


def test_tableau_facts_speak_field_specs(workbook):
    facts = tableau_facts(workbook, "Sales by Category")
    assert facts["mark"] == "Area"
    assert "Order Date:month" in facts["columns_shelf"]
    assert facts["encodings"]["color"] == "Order Profitable?"  # a dimension calc: a column
    tooltip = tableau_facts(workbook, TOOLTIP)
    assert tooltip["shown_in_tooltip_of"] == ["profit ratio by geography"]
    assert tooltip["sort"] == [{"field": "profit ratio:measure", "sorts": "City", "direction": "asc"}]
    dashboard = tableau_facts(workbook, DASHBOARD)
    assert "Key Performance Indicators" in dashboard["shows_sheets"]
    assert tableau_facts(workbook, "No such sheet")["note"].startswith("not found")


def _problem(key: str, severity: int, **more) -> Problem:
    level = "model" if key.startswith("(model)") else "page"
    return Problem(key=key, source=ProblemSource.DERIVED, level=level, severity=severity, detail=more.pop("detail", ""),
                   pages=more.pop("pages", [key.split("::")[0]]), **more)


def test_the_round_brief_numbers_its_targets_and_carries_the_evidence(tmp_path):
    targets = [
        _problem("(model)::untranslated: measure 'profit ratio'", 1, detail="still BLANK()", pages=["Map", "Trend"]),
        _problem("P::title", 4, detail="expected 'T'", attempts=1),
    ]
    others = [_problem("Q::sort", 3, detail="no sort")]
    parked = [_problem("R::judge:colour", 2, status="parked", note="skipped: the theme's palette")]
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")

    content = build_round_brief(2, targets, others, parked, [("Page 'P'", "facts here")],
                                [("Image: 'P' in Tableau (view 1).", image)])

    text = content[0]["text"]
    assert text.startswith("Round 2. Fix these problems:")
    assert "1. S1 model (model)::untranslated: measure 'profit ratio': still BLANK() (pages: Map, Trend)" in text
    assert "2. S4 page P::title: expected 'T' (pages: P) [targeted 1 time(s) before]" in text
    assert "- S3 page Q::sort: no sort" in text  # the rest of the list, as context
    assert "Set aside, don't retry:\n- R::judge:colour: skipped: the theme's palette" in text
    assert "== Page 'P' ==\nfacts here" in text
    assert content[1]["text"] == "Image: 'P' in Tableau (view 1)."
    assert content[2]["image_url"]["url"].startswith("data:image/png;base64,")


def test_the_round_report_says_what_happened_to_each_target():
    targets = ["(model)::untranslated: measure 'x'", "P::title", "Q::judge:colour"]
    text = "CHANGED: translated x, set the title\nFIXED 1\nTRIED 2: the title has a dynamic part\nSKIPPED 3: the palette is the theme's\nSKIPPED 9: no such target"

    assert round_report(text, targets) == {
        "(model)::untranslated: measure 'x'": ("FIXED", ""),
        "P::title": ("TRIED", "the title has a dynamic part"),
        "Q::judge:colour": ("SKIPPED", "the palette is the theme's"),
    }


def test_the_agent_reads_and_writes_the_reports_own_files(files):
    tools = _tools(files)
    assert set(tools) == {
        "list_pages", "read_page", "read_visual", "write_page", "write_visual", "list_model_fields",
        "lookup_visual_type", "lookup_formatting", "encode_literal", "check_issues",
    }
    assert set(tools["write_visual"].args) == {"visual", "content", "page_name"}  # what the model sees

    pages = json.loads(tools["list_pages"].invoke({}))
    assert {p["page"] for p in pages} >= {TOOLTIP, DASHBOARD}
    original = tools["read_visual"].invoke({"visual": TOOLTIP})  # by the sheet it shows
    assert tools["read_visual"].invoke({"visual": "Profit Ratio by City"}) == original  # by its title
    saved = tools["write_visual"].invoke({"visual": TOOLTIP, "content": _retitled(original, "Profit ratio, by city")})
    assert saved == f"Saved visual {json.loads(original)['name']!r} on page {TOOLTIP!r}. Validation: no errors."
    assert files.overview(TOOLTIP)["visuals"][0]["title"] == "Profit ratio, by city"
    # On the dashboard, the KPI table shows its custom title; the overview says which sheet it is.
    kpi = next(v for v in files.overview(DASHBOARD)["visuals"] if v["title"] == "Executive Overview - Profitability")
    assert kpi["sheet"] == "Key Performance Indicators"
    assert "Profit" in json.loads(tools["list_model_fields"].invoke({}))["Orders"]["columns"]
    assert tools["check_issues"].invoke({}) == "checked"


def test_a_save_reports_the_validators_errors(files):
    tools = _tools(files, errors=["REFERENCE page 'P', visual 'V': 'Orders'[Proffit] isn't a column of Orders"])
    original = tools["read_visual"].invoke({"visual": TOOLTIP})
    result = tools["write_visual"].invoke({"visual": TOOLTIP, "content": json.loads(original)})
    assert "the project now has 1 error(s); fix them" in result and "Proffit" in result


def test_other_pages_can_be_read_and_written_by_name(files):
    # A viz-in-tooltip link is set on the host's visual (on the dashboard), not on the tooltip page.
    tools = _tools(files)
    host = json.loads(tools["read_visual"].invoke({"visual": "profit ratio by geography", "page_name": DASHBOARD}))
    host["visual"].setdefault("visualContainerObjects", {})["visualTooltip"] = [{"properties": {}}]
    result = tools["write_visual"].invoke({
        "visual": host["name"], "content": host, "page_name": DASHBOARD,
    })
    assert result.startswith("Saved visual")
    page = json.loads(tools["read_page"].invoke({}))
    page.update({"type": "Tooltip", "visibility": "HiddenInViewMode"})
    assert tools["write_page"].invoke({"content": page}).startswith("Saved page")
    assert {p["page"]: p["type"] for p in files.pages()}[TOOLTIP] == "Tooltip"


def test_a_new_name_creates_a_visual_on_the_page(files):
    tools = _tools(files)
    template = json.loads(tools["read_visual"].invoke({"visual": TOOLTIP}))
    template["name"] = "subtitleBox01"
    result = tools["write_visual"].invoke({"visual": "subtitleBox01", "content": template})
    assert result.startswith("Created visual 'subtitleBox01'")
    assert "subtitleBox01" in {v["name"] for p in files.pages() if p["page"] == TOOLTIP for v in p["visuals"]}


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (lambda t, v: t["write_visual"].invoke({"visual": TOOLTIP, "content": {**v, "name": "other"}}),
         "can't be renamed"),
        (lambda t, v: t["write_visual"].invoke({"visual": "../../escape", "content": v}), "new name of letters"),
        (lambda t, v: t["write_visual"].invoke({"visual": "newOne", "content": v}), 'must have "name"'),
        (lambda t, v: t["write_visual"].invoke({"visual": TOOLTIP, "content": {k: x for k, x in v.items() if k != "annotations"}}),
         "t2pbi.sheet ('Tooltip: Profit Ratio by City') ties it to its Tableau sheet"),
        (lambda t, v: t["read_visual"].invoke({"visual": "x", "page_name": "Nowhere"}), "no page named"),
        (lambda t, v: t["write_page"].invoke({"content": {"name": "renamed"}}), "can't be renamed"),
    ],
)
def test_writes_stay_inside_the_reports_files(files, call, message):
    tools = _tools(files)
    visual = json.loads(tools["read_visual"].invoke({"visual": TOOLTIP}))
    before = sorted(p.as_posix() for p in files.root.rglob("*.json"))
    result = call(tools, visual)
    assert result.startswith("Refused:") and message in result
    assert sorted(p.as_posix() for p in files.root.rglob("*.json")) == before  # nothing new written


def test_a_saved_file_is_one_json_object(files):
    with pytest.raises(ReportFileError, match="one JSON object"):
        files.write_visual(TOOLTIP, TOOLTIP, [1, 2])


def test_a_file_sent_as_a_string_is_answered_with_the_tools_schema(files, scripted_agent_chat):
    # The model is told the argument's type, not left to guess; nothing is saved.
    original = files.read_visual(TOOLTIP, TOOLTIP)
    chat = scripted_agent_chat(scripts=[[
        ("write_visual", {"visual": TOOLTIP, "content": original}), "NO CHANGE: the save was refused",
    ]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error is None and run.summary == "the save was refused"
    assert "content" in chat.tool_results[0] and "valid dictionary" in chat.tool_results[0]
    assert files.read_visual(TOOLTIP, TOOLTIP) == original


def test_an_argument_a_tool_doesnt_take_is_refused_not_dropped(files, scripted_agent_chat):
    # Seen with the real model: a visual's "annotations" sent beside its file, not in it. Dropped
    # silently, the save lost the visual's tie to its Tableau sheet.
    original = files.read_visual(TOOLTIP, TOOLTIP)
    data = json.loads(original)
    annotations = data.pop("annotations")
    chat = scripted_agent_chat(scripts=[[
        ("write_visual", {"visual": TOOLTIP, "content": data, "annotations": annotations}), "NO CHANGE: refused",
    ]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error is None
    assert "annotations" in chat.tool_results[0] and "Extra inputs are not permitted" in chat.tool_results[0]
    assert files.read_visual(TOOLTIP, TOOLTIP) == original


def test_a_call_whose_arguments_dont_parse_is_answered_and_the_run_goes_on(files, scripted_agent_chat):
    # Before, a message with no valid tool call was taken for the final answer: the round ended
    # with no report.
    broken = json.dumps({"visual": TOOLTIP, "content": {"name": "x"}}) + "}"  # one brace too many
    chat = scripted_agent_chat(scripts=[[{"invalid": ("write_visual", broken)}, "NO CHANGE: retried\nTRIED 1: x"]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error is None and run.summary == "retried" and run.model_calls == 2
    reply = chat.tool_results[0]
    assert reply.startswith("Refused: the arguments of this write_visual call aren't valid JSON (Extra data)")
    assert "line 1, column" in reply and reply.rstrip().endswith("send the call again with valid JSON.")


def test_valid_calls_in_a_message_with_an_invalid_one_still_run(files, scripted_agent_chat):
    chat = scripted_agent_chat(scripts=[[
        [("list_pages", {}), {"invalid": ("write_visual", '{"visual": ')}], "NO CHANGE: done",
    ]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error is None and run.tool_calls == 1
    assert any(r.startswith("Refused: the arguments of this write_visual") for r in chat.tool_results)
    assert any(TOOLTIP in r for r in chat.tool_results)  # list_pages answered


def test_a_json_error_is_shown_where_it_is():
    text = '{\n  "name": "v1",\n  "title": {"Value": "\'Profit\'"}}}\n}'
    pos = text.index("}}}") + 2
    shown = where_json_breaks(text, pos)
    assert shown.startswith("line 3, column ")
    excerpt, marker = shown.splitlines()[1:]
    assert excerpt == '  "title": {"Value": "\'Profit\'"}}}' and excerpt[len(marker) - 1] == "}"
    # A long single-line text shows only the window around the error.
    long = '{"a": "' + "x" * 500 + '"' + ' "b": 1}'
    excerpt, marker = where_json_breaks(long, 508).splitlines()[1:]
    assert len(excerpt) <= 120 and marker.endswith("^") and excerpt[len(marker) - 1] == " "
    assert "Expecting ',' delimiter" in invalid_call_reply({"name": "write_visual", "args": long})


def test_lookups_say_when_microsofts_cli_is_missing(files, monkeypatch):
    monkeypatch.setattr(agent, "run_report_author", lambda *args: None)
    assert _tools(files)["lookup_visual_type"].invoke({"visual_type": "areaChart"}).startswith("Lookup unavailable")


@pytest.mark.external("powerbi-report-author")
def test_lookups_answer_from_microsofts_cli(files):
    tools = _tools(files)
    roles = json.loads(tools["lookup_visual_type"].invoke({"visual_type": "stackedAreaChart"}))["roles"]
    assert roles["Tooltips"]["kind"] == "Measure"
    literal = json.loads(tools["encode_literal"].invoke({"value": "Profit Ratio by City", "kind": "string"}))
    assert "'Profit Ratio by City'" in json.dumps(literal)
    assert "legend" in tools["lookup_formatting"].invoke({"visual_type": "areaChart"})
    # A search is a regex: its "|" reaches the CLI, not cmd.exe (which read it as a pipe).
    assert "dataPoint" in tools["lookup_formatting"].invoke({"visual_type": "azureMap", "search": "color|fill"})


def test_a_run_reports_its_summary_and_tool_calls(files, scripted_agent_chat):
    chat = scripted_agent_chat(scripts=[[
        ("read_visual", {"visual": TOOLTIP}),
        ("write_visual", lambda results: {"visual": TOOLTIP, "content": _retitled(results[-1], "X")}),
        "CHANGED: set the title",
    ]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "brief"}])
    assert (run.summary, run.tool_calls, run.model_calls, run.error) == ("set the title", 2, 3, None)
    assert files.overview(TOOLTIP)["visuals"][0]["title"] == "X"


def test_a_run_stops_at_its_budget(files, scripted_agent_chat):
    looping = scripted_agent_chat(scripts=[[("list_pages", {})]])  # never finishes
    run = run_agent(looping, list(_tools(files).values()), [{"type": "text", "text": "b"}], max_steps=3)
    assert run.error == "stopped after 3 model calls (budget)"


def test_a_run_counts_its_calls_and_tokens_by_kind_even_when_cut_off(files, scripted_agent_chat):
    usage = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
             "input_token_details": {"cache_read": 768}, "output_token_details": {"reasoning": 150}}
    looping = scripted_agent_chat(scripts=[[("list_pages", {})]], usage=usage)
    run = run_agent(looping, list(_tools(files).values()), [{"type": "text", "text": "b"}], max_steps=3)
    assert run.error and run.model_calls == 3
    assert run.usage == Usage(input=3000, cached=2304, output=600, reasoning=450)


def test_a_provider_error_ends_the_run_without_raising(files, scripted_agent_chat):
    class Failing(scripted_agent_chat):
        def _generate(self, *args, **kwargs):
            raise RuntimeError("Error code: 400 - content filter")

    run = run_agent(Failing(scripts=[]), list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error and "400" in run.error


def test_several_saves_in_one_message_all_land(files, scripted_agent_chat):
    # The agent's tool node runs one message's calls on parallel threads; the tools' lock keeps
    # each read-and-save whole.
    visuals = [v for p in files.pages() if p["page"] == DASHBOARD for v in p["visuals"] if v["visualType"] != "slicer"]
    texts = {v["name"]: files.read_visual(DASHBOARD, v["name"]) for v in visuals}
    saves = [("write_visual", {"visual": name, "content": _retitled(text, f"T{i}"), "page_name": DASHBOARD})
             for i, (name, text) in enumerate(texts.items())]
    chat = scripted_agent_chat(scripts=[[saves, "CHANGED: retitled"]])
    run = run_agent(chat, list(_tools(files).values()), [{"type": "text", "text": "b"}])
    assert run.error is None and run.tool_calls == len(saves)
    titles = {v["title"] for v in files.overview(DASHBOARD)["visuals"]}
    assert {f"T{i}" for i in range(len(saves))} <= titles


def test_a_title_from_a_measure_is_shown_with_its_dax_and_passes_its_check(files, workbook):
    """Round 8 of Book1's extra rounds, replayed: the Sales by Category title made to follow the
    State/Province selection, as Tableau's does. The agents and the judge see the measure and its
    DAX; the title check reads the text it starts with (it read no title, DEVLOG 2026-12-15)."""

    from t2pbi.fidelity import read_project, score_structural
    from t2pbi.fidelity.derived import derive_expectations
    from t2pbi.refine.judge import describe_visual
    from t2pbi.refine.review import failures

    path = files._visual(DASHBOARD, "Sales by Category")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"] = {
        "Measure": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Sales by Category Title"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    tmdl = next(files.root.glob("*.SemanticModel/definition/tables/Orders.tmdl"))
    tmdl.write_text(tmdl.read_text(encoding="utf-8").replace(
        "\tpartition ", "\tmeasure 'Sales by Category Title' = \"Sales by Category \" & "
        "SELECTEDVALUE('Orders'[State/Province], \"All\")\n\n\tpartition ", 1), encoding="utf-8")

    shown = next(v for v in files.overview(DASHBOARD)["visuals"] if v["sheet"] == "Sales by Category")
    assert shown["title"] == "Sales by Category"
    assert shown["title_from"] == ("measure 'Sales by Category Title' = \"Sales by Category \" & "
                                   "SELECTEDVALUE('Orders'[State/Province], \"All\")")
    project = read_project(files.root)
    visual = next(v for v in project.page(DASHBOARD).visuals if v.sheet == "Sales by Category")
    assert describe_visual(visual).endswith("'Sales by Category …' from the measure 'Sales by Category Title')")
    results = score_structural(derive_expectations(workbook, BOOK1.name), project)
    title = next(r for r in results if r.sheet == "Sales by Category" and r.check == "title")
    assert title.passed and f"{DASHBOARD}::visual 'Sales by Category': title" not in failures(results)
