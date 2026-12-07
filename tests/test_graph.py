"""Tests for the migration graph: its shape, its routing, and its loops."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from t2pbi.graph import (
    MigrationContext,
    MigrationState,
    build_graph,
    migrate,
    nodes,
    recursion_limit,
)
from t2pbi.ingest import load_workbook
from t2pbi.ir.tableau_ir import TableauCalculatedField
from t2pbi.llm import NoAnswerChat
from t2pbi.mapping.model_mapper import UNTRANSLATED_DAX
from t2pbi.mapping.report import IssueSeverity
from t2pbi.parse import parse_workbook
from t2pbi.refine.worklist import WorkItem
from t2pbi.refine.workspace import Workspace

_BROKEN = "SUM('Superstore'[Sales]"
_VALID = "SUM('Superstore'[Sales])"


def _run(twb, out_dir, context: MigrationContext) -> tuple[list[str], MigrationState]:
    """Run the graph once; return the node names in execution order and the final state."""

    visited: list[str] = []
    final: dict = {}
    for mode, chunk in build_graph().stream(
        MigrationState(input_path=str(twb), out_dir=str(out_dir)),
        {"recursion_limit": recursion_limit(context)},
        context=context,
        stream_mode=["updates", "values"],
    ):
        if mode == "updates":
            visited.extend(chunk)
        else:
            final = chunk
    return visited, MigrationState.model_validate(final)


def test_graph_shape():
    graph = build_graph().get_graph()
    assert set(graph.nodes) == {
        "__start__",
        "ingest",
        "unpack_extracts",
        "map_model",
        "translate_expressions",
        "validate_expressions",
        "map_visuals",
        "assemble",
        "validate_tmdl",
        "validate_pbir",
        "prepare_workspace",
        "open_desktop",
        "assess",
        "pick_item",
        "fix_item",
        "review_item",
        "sync_desktop",
        "finalize_refine",
        "__end__",
    }
    edges = {(e.source, e.target, e.data, e.conditional) for e in graph.edges}
    assert ("ingest", "unpack_extracts", "packaged_data", True) in edges
    assert ("ingest", "map_model", "source_connections", True) in edges
    assert ("unpack_extracts", "map_model", None, False) in edges
    # Decisions are conditional edges with named routes, not branches hidden inside nodes.
    assert ("map_model", "translate_expressions", "translate", True) in edges
    assert ("map_model", "map_visuals", "nothing_to_translate", True) in edges
    assert ("validate_expressions", "translate_expressions", "repair", True) in edges
    assert ("validate_expressions", "map_visuals", "done", True) in edges
    assert ("map_visuals", "assemble", None, False) in edges
    assert ("assemble", "validate_tmdl", "validate", True) in edges
    assert ("assemble", "__end__", "skip", True) in edges
    assert ("validate_tmdl", "validate_pbir", None, False) in edges
    assert ("validate_pbir", "prepare_workspace", "refine", True) in edges
    assert ("validate_pbir", "__end__", "done", True) in edges
    assert ("prepare_workspace", "open_desktop", "desktop", True) in edges
    assert ("prepare_workspace", "assess", "checks_only", True) in edges
    assert ("open_desktop", "assess", None, False) in edges
    # The refinement loop: the agent (fix_item) proposes, review_item keeps or reverts.
    assert ("assess", "pick_item", "work", True) in edges
    assert ("assess", "finalize_refine", "done", True) in edges
    assert ("pick_item", "fix_item", None, False) in edges
    assert ("fix_item", "review_item", "review", True) in edges
    assert ("review_item", "pick_item", "work", True) in edges
    assert ("review_item", "finalize_refine", "done", True) in edges
    # Desktop never reloads a changed model: it's reopened before the review of a model change,
    # and after the revert of one.
    assert ("fix_item", "sync_desktop", "sync", True) in edges
    assert ("review_item", "sync_desktop", "sync", True) in edges
    assert ("sync_desktop", "review_item", "review", True) in edges
    assert ("sync_desktop", "pick_item", "work", True) in edges
    assert ("sync_desktop", "finalize_refine", "done", True) in edges
    assert ("finalize_refine", "__end__", None, False) in edges


def test_every_run_translates_with_the_llm(superstore_twb, tmp_path):
    """There is no path around the LLM: a model that never answers still gets every attempt."""

    visited, _ = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    assert visited == [
        "ingest",
        "map_model",
        "translate_expressions", "validate_expressions",  # first attempt
        "translate_expressions", "validate_expressions",  # repair
        "map_visuals",
        "assemble",
    ]


def test_a_run_without_a_chat_model_is_refused(superstore_twb, tmp_path):
    import pytest

    with pytest.raises(ValueError, match="t2pbi needs an LLM"):
        migrate(superstore_twb, tmp_path, MigrationContext(chat_model=None, run_output_validation=False))


def test_repair_loop_fixes_unbalanced_dax(superstore_twb, tmp_path, fake_chat):
    # First pass: the first field gets broken DAX, the second valid. The repair pass fixes the first.
    chat = fake_chat([_BROKEN, _VALID])
    visited, state = _run(
        superstore_twb, tmp_path, MigrationContext(chat_model=chat, run_output_validation=False)
    )

    assert visited[2:6] == [
        "translate_expressions",
        "validate_expressions",
        "translate_expressions",
        "validate_expressions",
    ]
    assert all(m.expression == _VALID for m in state.model.tables[0].measures if m.display_folder != "Parameters")
    assert not [i for i in state.issues if i.severity is IssueSeverity.ERROR]

    # Only the rejected field is retried, and its prompt carries the rejection reason.
    repairs = [p for p in chat.prompts if "previous attempt was invalid" in p]
    assert len(chat.prompts) == 3
    assert len(repairs) == 1
    assert "Unbalanced parenthesis" in repairs[0]


def test_attempt_budget_ends_loop_with_errors(superstore_twb, tmp_path, fake_chat):
    chat = fake_chat(_BROKEN)  # always unbalanced
    context = MigrationContext(chat_model=chat, run_output_validation=False, max_translation_attempts=3)

    visited, state = _run(superstore_twb, tmp_path, context)

    assert visited.count("translate_expressions") == 3
    assert visited.count("validate_expressions") == 3
    for measure in state.model.tables[0].measures:
        if measure.display_folder != "Parameters":
            assert measure.expression == UNTRANSLATED_DAX
    errors =[i for i in state.issues if i.severity is IssueSeverity.ERROR]
    assert len(errors) == 2
    assert all("Could not produce valid DAX" in i.message for i in errors)


def test_output_validation_runs_both_validators_when_enabled(superstore_twb, tmp_path, monkeypatch):
    pbir = {"result": "succeeded", "errorCount": 0, "warningCount": 0, "diagnostics": {}}
    tmdl = {
        "result": "failed",
        "diagnostics": [
            {"severity": "error", "kind": "format", "file": "./tables/T", "line": 4,
             "message": "TMDL Format Error:\r\n\tInvalid indentation was detected!"}
        ],
    }
    seen_paths = []
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: pbir)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda path: seen_paths.append(path) or tmdl)

    visited, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=True))

    assert visited[-2:] == ["validate_tmdl", "validate_pbir"]
    assert seen_paths == [tmp_path / "superstore.SemanticModel" / "definition"]
    assert any(i.stage == "pbir" and "succeeded" in i.message for i in state.issues)
    tmdl_errors = [i for i in state.issues if i.stage == "tmdl" and i.severity is IssueSeverity.ERROR]
    assert [(i.object_name, i.message) for i in tmdl_errors] == [
        ("./tables/T:4", "TMDL format error: TMDL Format Error: Invalid indentation was detected!")
    ]


def test_a_validator_that_doesnt_run_is_a_warning_the_project_wasnt_validated(superstore_twb, tmp_path, monkeypatch):
    """The CLI won't start without the validators; a library caller without them, or a tool that
    fails to run, still gets the project, with a warning per check that didn't happen."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)

    _, state = _run(superstore_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=True))

    validator_issues = [i for i in state.issues if i.stage in ("tmdl", "pbir") and i.object_name == "validator"]
    assert {(i.stage, i.severity) for i in validator_issues if "wasn't validated" in i.message} == {
        ("tmdl", IssueSeverity.WARNING), ("pbir", IssueSeverity.WARNING),
    }


def test_route_expressions():
    with_llm = SimpleNamespace(context=MigrationContext(chat_model=object()))
    empty = MigrationState(input_path="x", out_dir="y")
    pending = empty.model_copy(
        update={"pending_expressions": {"T::m": TableauCalculatedField(name="[m]", formula="1")}}
    )

    assert nodes.route_expressions(empty, with_llm) == "nothing_to_translate"
    assert nodes.route_expressions(pending, with_llm) == "translate"


def test_route_refine():
    state = MigrationState(input_path="x", out_dir="y")
    assert nodes.route_refine(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))) == "done"
    asked = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), refine=True))
    assert nodes.route_refine(state, asked) == "refine"


def test_refine_builds_a_workspace_and_a_work_list(book1_twb, tmp_path, monkeypatch, fake_chat):
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    context = MigrationContext(
        chat_model=fake_chat("BLANK()"), refine=True, max_translation_attempts=1,
        use_desktop=False, max_refine_items=0,
    )

    visited, state = _run(book1_twb, tmp_path, context)

    assert visited[-3:] == ["prepare_workspace", "assess", "finalize_refine"]
    assert (tmp_path / ".git").is_dir() and state.refine_baseline
    pages = {item.page: item for item in state.work_items}
    # From the workbook alone (no oracle). The first pass now binds every field Book1's sheets
    # show (date levels included), so their pages carry no field problems.
    assert not any(p.check.startswith("fields[") for item in state.work_items for p in item.problems)
    # The first pass already makes the viz-in-tooltip sheet a tooltip page, linked from the map.
    assert not {"tooltip-page", "hidden"} & {p.check for p in pages["Tooltip: Profit Ratio by City"].problems}
    # Untranslated calcs are problems on the pages that show them.
    assert any(p.check == "report:measure[profit ratio]" for p in pages["Tooltip: Profit Ratio by City"].problems)
    assert any(i.stage == "refine" and i.message.startswith("To refine") for i in state.issues)


def test_packaged_data_is_opt_in():
    state = MigrationState(input_path="x.twbx", out_dir="y")
    default = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))
    assert nodes.route_packaged_data(state, default) == "source_connections"
    opted = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), use_packaged_data=True))
    assert nodes.route_packaged_data(state, opted) == "packaged_data"


def test_route_desktop_and_route_work():
    state = MigrationState(input_path="x", out_dir="y", work_items=[WorkItem(page="A"), WorkItem(page="B")])
    assert nodes.route_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat()))) == "desktop"
    assert nodes.route_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), use_desktop=False))) == "checks_only"
    budget = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), max_refine_items=2))
    assert nodes.route_work(state, budget) == "work"
    assert nodes.route_work(state.model_copy(update={"refine_picks": 2}), budget) == "done"
    assert nodes.route_work(state.model_copy(update={"work_items": []}), budget) == "done"


def test_open_desktop_compares_only_pages_with_a_user_screenshot(book1_sheets_twb, tmp_path, monkeypatch):
    """No thumbnail fallback: only pages with a user screenshot get a picture to be judged
    against. Desktop opens without any too: its model engine is evidence of its own."""

    opened: list = []

    async def no_data(_pbip):
        return None

    async def one_broken(_pid, measures):
        return {"profit ratio": "Column 'Proffit' cannot be found"} if "profit ratio" in measures else {}

    monkeypatch.setattr(nodes.bridge, "available", lambda: True)
    monkeypatch.setattr(nodes, "eula_accepted", lambda: True)
    monkeypatch.setattr(nodes.bridge, "open_report", lambda pbip: opened.append(pbip) or 4242)
    monkeypatch.setattr(nodes, "load_data", no_data)
    monkeypatch.setattr(nodes, "broken_measures", one_broken)
    project = migrate(book1_sheets_twb, tmp_path / "project", MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    state = MigrationState(
        input_path=str(book1_sheets_twb), out_dir=str(tmp_path), pbip_path=str(project.pbip_path),
        workbook=parse_workbook(load_workbook(book1_sheets_twb)),
    )

    def open_with(folder):
        return nodes.open_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), reference_images=folder)))

    none_given = open_with(None)
    assert none_given["desktop_pid"] == 4242 and none_given["references"] == {} and len(opened) == 1
    assert "No Tableau screenshots given" in none_given["issues"][0].message
    assert any("no page has Tableau screenshots" in i.message for i in none_given["issues"])
    # What the engine found wrong is a model error, and Desktop's model is fingerprinted.
    assert none_given["model_facts"] == {
        "(model)::validator: engine: measure 'profit ratio'": "Column 'Proffit' cannot be found"
    }
    assert none_given["desktop_model"] == nodes.model_fingerprint(project.pbip_path.parent)
    opened.clear()

    shots = tmp_path / "screenshots"
    for name in ("Sales by category/view.png", "Sales by category/legend.png", "Sales by segment/view.png",
                 "sales_by_segment/view.png", "Sales/view.png"):
        (shots / name).parent.mkdir(parents=True, exist_ok=True)
        (shots / name).write_bytes(b"")
    (shots / "loose.png").write_bytes(b"")
    some = open_with(str(shots))
    assert some["desktop_pid"] == 4242 and len(opened) == 1
    assert {s: [Path(p).name for p in ps] for s, ps in some["references"].items()} == {
        "Sales by Category": ["legend.png", "view.png"]
    }
    warnings = [i.message for i in some["issues"] if i.severity is IssueSeverity.WARNING]
    assert any("several screenshot folders match" in w for w in warnings)  # Sales by segment: not judged
    assert any("named after no sheet, not used: Sales." in w for w in warnings)
    assert any("outside a sheet's folder, not used: loose.png" in w for w in warnings)

    for image in (shots / "Sales by category").iterdir():
        image.unlink()  # left: an ambiguous pair, a misnamed folder, a loose file
    left = open_with(str(shots))
    assert left["references"] == {} and len(opened) == 2
    assert any("No page has screenshots" in i.message for i in left["issues"])


def test_open_desktop_judges_pages_only(book1_hidden_twb, tmp_path, monkeypatch):
    """A sheet hidden in Tableau has no page: its screenshot is set aside, not called misnamed."""

    async def no_data(_pbip):
        return None

    monkeypatch.setattr(nodes.bridge, "available", lambda: True)
    monkeypatch.setattr(nodes, "eula_accepted", lambda: True)
    monkeypatch.setattr(nodes.bridge, "open_report", lambda _pbip: 4242)
    monkeypatch.setattr(nodes, "load_data", no_data)
    monkeypatch.setattr(nodes, "broken_measures", _healthy)
    project = migrate(book1_hidden_twb, tmp_path / "project", MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    shots = tmp_path / "screenshots"
    for sheet in ("Executive Overview", "Sales by Category"):  # a dashboard, a hidden sheet on it
        (shots / sheet).mkdir(parents=True)
        (shots / sheet / "view.png").write_bytes(b"")
    state = MigrationState(
        input_path=str(book1_hidden_twb), out_dir=str(tmp_path), pbip_path=str(project.pbip_path),
        workbook=parse_workbook(load_workbook(book1_hidden_twb)),
    )

    update = nodes.open_desktop(state, SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), reference_images=str(shots))))

    assert set(update["references"]) == {"Executive Overview"}
    messages = [i.message for i in update["issues"]]
    assert any("without a page of their own, not judged: Sales by Category" in m for m in messages)
    assert not any("named after no sheet" in m for m in messages)
    assert any("1 of 2 page(s)" in m for m in messages)


def test_refine_loop_keeps_good_changes_and_reverts_bad_ones(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat,
                                                              first_pass_without):
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    kpi, tip, geo = "Key Performance Indicators", "Tooltip: Profit Ratio by City", "profit ratio by geography"
    first_pass_without(titles=[kpi], tooltip_pages=[tip])  # problems for the agent to fix
    chat = scripted_agent_chat(scripts=[
        # Run 1, "Key Performance Indicators" (most problems): the title Tableau displays.
        [("read_visual", {"visual": kpi}),
         ("write_visual", lambda r: {"visual": kpi, "content": _edit(r[-1], _title("Executive Overview - Profitability"))}),
         "CHANGED: set the title Tableau shows"],
        # Run 2, the tooltip sheet: removes a field the page needs -> refused, reverted.
        [("read_visual", {"visual": tip}),
         ("write_visual", lambda r: {"visual": tip, "content": _edit(r[-1], _drop_role("Y"))}),
         "CHANGED: removed the measure"],
        # Run 3, the retry with the review's reasons: make it the map's hover tooltip, which takes
        # its own page.json and the map's visual.json on the host page.
        [("check_page", {}), ("read_page", {}),
         ("write_page", lambda r: {"content": _edit(r[-1], _tooltip_page)}),
         ("read_visual", {"visual": geo, "page_name": geo}),
         ("write_visual", lambda r: {"visual": geo, "page_name": geo,
                                     "content": _edit(r[-1], _shows_tooltip(_page_named(r, tip)))}),
         "CHANGED: made it the map's tooltip"],
    ])
    context = MigrationContext(
        chat_model=chat, refine=True, use_desktop=False, max_refine_items=3, max_translation_attempts=1
    )

    visited, state = _run(book1_sheets_twb, tmp_path, context)

    assert visited[visited.index("assess"):] == [
        "assess", *["pick_item", "fix_item", "review_item"] * 3, "finalize_refine",
    ]
    assert [(o.page, o.outcome) for o in state.refine_log] == [
        ("Key Performance Indicators", "accepted"),
        ("Tooltip: Profit Ratio by City", "rejected"),
        ("Tooltip: Profit Ratio by City", "accepted"),
    ]
    assert any("now failing" in r for r in state.refine_log[1].reasons)
    # The retry was told why the first attempt was refused.
    assert "refused by the review" in chat.briefs[2] and "now failing" in chat.briefs[2]
    assert any(r.startswith("Still failing on this page") for r in chat.tool_results)  # check_page ran

    # One commit per kept change on top of the baseline; the refused edit left no trace.
    workspace = Workspace(state.pbip_path)
    log = [subject for _sha, subject in workspace.log()]
    assert log == [
        "Refine Tooltip: Profit Ratio by City: made it the map's tooltip",
        "Refine Key Performance Indicators: set the title Tableau shows",
        "Baseline: deterministic migration",
    ]
    assert workspace.diff() == ""
    assert "Tooltip: Profit Ratio by City::fields[profit ratio:measure]" not in state.failing_checks
    for fixed in ("Key Performance Indicators::title", "Tooltip: Profit Ratio by City::tooltip-page",
                  "Tooltip: Profit Ratio by City::hidden",
                  "Tooltip: Profit Ratio by City::tooltip-link[profit ratio by geography]"):
        assert fixed not in state.failing_checks
    assert len(state.failing_checks) == state.failing_at_start - 4

    summary = [i for i in state.issues if i.stage == "refine" and i.object_name == "summary"]
    assert summary and "kept 2 of 3" in summary[0].message
    assert any(i.object_name == "budget" for i in state.issues)  # pages left for lack of agent runs


def test_with_desktop_the_data_is_guarded_and_the_judge_is_told_about_it(book1_sheets_twb, tmp_path, monkeypatch,
                                                                        scripted_agent_chat, first_pass_without):
    """Desktop faked: the model engine says the map's measure is blank and that a visual which
    stops cross-filtering has no rows. A change that empties a visual is refused; the judge is told
    what the data says; a page's data facts the agent didn't touch stay on the books."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    kpi, geo = "Key Performance Indicators", "profit ratio by geography"
    first_pass_without(titles=[kpi])
    for name, fake in {"available": lambda: True, "open_report": lambda _pbip: 4242,
                       "reload": lambda _pid: None, "close": lambda _pid: None}.items():
        monkeypatch.setattr(nodes.bridge, name, fake)
    monkeypatch.setattr(nodes, "eula_accepted", lambda: True)

    async def no_data(_pid):
        return None

    monkeypatch.setattr(nodes, "load_data", no_data)
    monkeypatch.setattr(nodes, "broken_measures", _healthy)
    told: dict[str, list[list[str]]] = {}

    def judge(chat, pid, page_id, sheet, references, out, facts=()):
        told.setdefault(sheet.name, []).append(list(facts))
        return nodes.pictures.PageJudgement(score=5)

    monkeypatch.setattr(nodes.pictures, "judge_page", judge)
    out = tmp_path / "out"
    map_fact = f"{geo}::data: visual '{geo}' value[profit ratio]"

    def engine(_pid, _project, pages=None):
        facts = {map_fact: f"Visual '{geo}' shows no data for profit ratio."}
        for visual_json in out.rglob("visual.json"):
            data = json.loads(visual_json.read_text(encoding="utf-8"))
            if data["visual"].get("drillFilterOtherVisuals") is False:
                page = json.loads((visual_json.parents[2] / "page.json").read_text(encoding="utf-8"))["displayName"]
                facts[f"{page}::data: visual '{data['name']}' rows"] = "no rows"
        return {k: v for k, v in facts.items() if pages is None or k.split("::")[0] in pages}, None

    monkeypatch.setattr(nodes, "_data_facts", engine)
    refs = tmp_path / "refs"
    for sheet in (kpi, geo):
        (refs / sheet).mkdir(parents=True)
        (refs / sheet / "view.png").write_bytes(b"")

    def no_cross_filtering(visual: dict) -> None:
        _title("Executive Overview - Profitability")(visual)
        visual["visual"]["drillFilterOtherVisuals"] = False

    chat = scripted_agent_chat(scripts=[
        [("read_visual", {"visual": kpi}),
         ("write_visual", lambda r: {"visual": kpi, "content": _edit(r[-1], no_cross_filtering)}),
         "CHANGED: set the title, stopped cross-filtering"],
        [("read_visual", {"visual": kpi}),
         ("write_visual", lambda r: {"visual": kpi, "content": _edit(r[-1], _title("Executive Overview - Profitability"))}),
         "CHANGED: set the title"],
    ])
    context = MigrationContext(chat_model=chat, refine=True, use_desktop=True, reference_images=str(refs),
                               max_refine_items=2, max_translation_attempts=1)

    _visited, state = _run(book1_sheets_twb, out, context)

    assert [(o.page, o.outcome) for o in state.refine_log] == [(kpi, "rejected"), (kpi, "accepted")]
    assert any("now failing" in r and "data: visual" in r for r in state.refine_log[0].reasons)
    assert told[geo] == [[f"Visual '{geo}' shows no data for profit ratio."]]  # the judge heard the data
    assert map_fact in state.failing_checks  # not the page under review: carried over, still failing
    assert not [k for k in state.failing_checks if k.startswith(f"{kpi}::data:")]


def test_model_changes_are_checked_by_the_engine_and_reviewed_on_a_reopened_desktop(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, first_pass_without
):
    """Desktop faked. A calculated column the first pass could not translate (``BLANK()``) gets
    its DAX: kept, reviewed on a Desktop reopened on the new model. A column whose DAX breaks the
    data load: the engine says so at the save, the reopened Desktop's refresh fails, the change is
    refused, and Desktop is reopened on the reverted model."""

    from t2pbi.desktop.modeling import ModelingError
    from t2pbi.refine import review

    for module in (nodes, review):
        monkeypatch.setattr(module, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(review, "run_tmdl_validation", lambda _path: None)
    out = tmp_path / "out"
    pids, opened, closed = iter(range(100, 200)), [], []
    for name, fake in {"available": lambda: True, "open_report": lambda _pbip: opened.append(next(pids)) or opened[-1],
                       "reload": lambda _pid: None, "close": closed.append}.items():
        monkeypatch.setattr(nodes.bridge, name, fake)
    monkeypatch.setattr(nodes, "eula_accepted", lambda: True)

    async def load_data(_pid):
        if any("BROKEN" in t.read_text(encoding="utf-8") for t in out.rglob("*.tmdl")):
            raise ModelingError('model_operations RefreshWithXMLA: {"message":"The name \\u0027BROKEN\\u0027 isn\\u0027t a function."}')

    checked: list[tuple[int, list[str]]] = []

    async def check_model_dax(pid, definitions):
        checked.append((pid, [d.name for d in definitions]))
        return [f"column {d.name!r}: The name 'BROKEN' isn't a function." for d in definitions if "BROKEN" in d.expression]

    monkeypatch.setattr(nodes, "load_data", load_data)
    monkeypatch.setattr(nodes, "broken_measures", _healthy)
    monkeypatch.setattr(nodes, "check_model_dax", check_model_dax)
    monkeypatch.setattr(nodes, "_data_facts", lambda _pid, _project, pages=None: ({}, None))
    category, segment = "Key Performance Indicators", "Tooltip: Profit Ratio by City"
    first_pass_without(titles=[category])  # the pages that have work to do
    work_list = nodes.build_work_list
    monkeypatch.setattr(nodes, "build_work_list", lambda *a, **k: sorted(
        (i for i in work_list(*a, **k) if i.page in (category, segment)), key=lambda i: i.page != category
    ))
    chat = scripted_agent_chat(scripts=[
        [("write_model_object", {"table": "Orders", "tmdl": (
            "column 'Order Profitable?' = CALCULATE(SUM('Orders'[Profit]), ALLEXCEPT('Orders', 'Orders'[Order ID])) > 0\n"
            "\tdataType: boolean\n\tsummarizeBy: none")}),
         ("read_visual", {"visual": category}),
         ("write_visual", lambda r: {"visual": category, "content": _edit(r[-1], _title("Executive Overview - Profitability"))}),
         "CHANGED: translated Order Profitable? and set the title"],
        [("write_model_object", {"table": "Orders", "tmdl": "column 'Segment Profitable?' = BROKEN(1)\n\tdataType: boolean"}),
         "CHANGED: added a column"],
    ])
    context = MigrationContext(chat_model=chat, refine=True, max_refine_items=2, max_translation_attempts=1)

    visited, state = _run(book1_sheets_twb, out, context)

    assert visited[visited.index("assess"):] == [
        "assess",
        "pick_item", "fix_item", "sync_desktop", "review_item",  # Desktop reopened on the new model
        "pick_item", "fix_item", "sync_desktop", "review_item",
        "sync_desktop",  # ... and on the reverted one
        "finalize_refine",
    ]
    assert [(o.page, o.outcome) for o in state.refine_log] == [(category, "accepted"), (segment, "rejected")]
    assert any("validators reject it" in r and "data refresh" in r for r in state.refine_log[1].reasons)
    # The engine checked each save against the Desktop open at the time, on what changed since the commit.
    assert checked == [(100, ["Order Profitable?"]), (101, ["Segment Profitable?"])]
    assert any("DAX column 'Segment Profitable?': The name 'BROKEN'" in r for r in chat.tool_results)
    assert opened == [100, 101, 102, 103] and closed == [100, 101, 102, 103]

    orders = (next(out.glob("*.SemanticModel")) / "definition" / "tables" / "Orders.tmdl").read_text(encoding="utf-8")
    assert "\tcolumn 'Order Profitable?' = CALCULATE(" in orders
    assert "measure 'Order Profitable?'" not in orders and "BROKEN" not in orders
    assert "BLANK()" not in next(
        line for line in orders.splitlines() if "column 'Order Profitable?'" in line
    )
    assert f"{category}::title" not in state.failing_checks
    assert review.REFRESH_FAILED not in state.failing_checks
    latest = Workspace(state.pbip_path).log()[0][1]
    assert latest.startswith(f"Refine {category}: translated Order Profitable?")


def _edit(text: str, change) -> str:
    """A file the agent read, changed by ``change`` (which edits the parsed JSON in place)."""

    data = json.loads(text)
    change(data)
    return json.dumps(data)


def _literal(value: str) -> dict:
    return {"expr": {"Literal": {"Value": value}}}


def _title(title: str):
    def change(visual: dict) -> None:
        visual["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"] = _literal(f"'{title}'")
    return change


def _drop_role(role: str):
    return lambda visual: visual["visual"]["query"]["queryState"].pop(role)


def _tooltip_page(page: dict) -> None:
    page.update({
        "type": "Tooltip", "visibility": "HiddenInViewMode", "displayOption": "ActualSize",
        "width": 320, "height": 240, "pageBinding": {"name": "tip0000000000000001", "type": "Tooltip"},
    })


def _page_named(results: list[str], display_name: str) -> str:
    """The ``name`` of the page whose page.json the agent read earlier in the run."""

    for text in results:
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("displayName") == display_name:
            return data["name"]
    raise AssertionError(f"page {display_name!r} wasn't read")


def _shows_tooltip(page_name: str):
    def change(visual: dict) -> None:
        visual["visual"].setdefault("visualContainerObjects", {})["visualTooltip"] = [{"properties": {
            "show": _literal("true"), "type": _literal("'Canvas'"), "section": _literal(f"'{page_name}'"),
        }}]
    return change


def _misspell_a_kpi_field(monkeypatch) -> dict:
    """Make the first pass write the KPI table's first field misspelled (``Sales`` -> ``Salesx``),
    so the reference check reports an error the first pass leaves behind."""

    from t2pbi.refine import review

    for module in (nodes, review):
        monkeypatch.setattr(module, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(review, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    original, misspelt = nodes.assemble_pbip, {}

    def assemble_with_a_typo(*args, **kwargs):
        pbip = original(*args, **kwargs)
        for page_json in Path(pbip).parent.glob("*.Report/definition/pages/*/page.json"):
            if json.loads(page_json.read_text(encoding="utf-8"))["displayName"] == "Key Performance Indicators":
                visual_json = next(page_json.parent.glob("visuals/*/visual.json"))
                data = json.loads(visual_json.read_text(encoding="utf-8"))
                field = data["visual"]["query"]["queryState"]["Values"]["projections"][0]["field"]
                column = field.get("Aggregation", {}).get("Expression", field).get("Column") or field["Measure"]
                misspelt["name"] = column["Property"]
                column["Property"] += "x"
                visual_json.write_text(json.dumps(data), encoding="utf-8")
        return pbip

    monkeypatch.setattr(nodes, "assemble_pbip", assemble_with_a_typo)
    return misspelt


def test_a_validator_error_left_by_the_first_pass_is_work_for_the_agent(book1_sheets_twb, tmp_path, monkeypatch,
                                                                        scripted_agent_chat):
    misspelt = _misspell_a_kpi_field(monkeypatch)
    kpi = "Key Performance Indicators"

    def respell(results):
        name = misspelt["name"]
        return {"visual": kpi, "content": results[-1].replace(f'"{name}x"', f'"{name}"')}

    chat = scripted_agent_chat(scripts=[[("read_visual", {"visual": kpi}), ("write_visual", respell),
                                         "CHANGED: fixed the misspelt field"]])
    context = MigrationContext(chat_model=chat, refine=True, use_desktop=False, max_refine_items=1,
                               max_translation_attempts=1)

    result = migrate(book1_sheets_twb, tmp_path, context)

    # The first pass reported it, and the agent's brief listed it as a problem on its page.
    typo = f"[{misspelt['name']}x]"
    assert any(i.stage == "pbir" and typo in i.message for i in result.report.issues if i.severity is IssueSeverity.ERROR)
    # Validator errors name the visual by its title: the KPI table shows its custom title.
    assert "[validator] validator: visual 'Executive Overview - Profitability'" in chat.briefs[0]
    kept = [i for i in result.report.issues if i.message.startswith("Kept as commit")]
    assert kept and "validator: visual 'Executive Overview - Profitability'" in (kept[0].detail or "")
    # Fixed: no validator error remains, even though the first pass's report still has it.
    assert not [e for e in result.errors if "validator:" in e or e.startswith("pbir")]


def test_errors_the_agent_leaves_are_reported_at_the_end(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat):
    _misspell_a_kpi_field(monkeypatch)
    chat = scripted_agent_chat(scripts=[["NO CHANGE: can't tell what the field should be"]])
    context = MigrationContext(chat_model=chat, refine=True, use_desktop=False, max_refine_items=1,
                               max_translation_attempts=1)

    result = migrate(book1_sheets_twb, tmp_path, context)

    remaining = [e for e in result.errors if "validator:" in e]
    assert remaining and remaining[0].startswith("Key Performance Indicators::validator: visual 'Executive Overview")


def test_commit_subjects_fit_git_conventions():
    short = nodes._commit_message("Page", "set the title", ["fixed: title"])
    assert short == "Refine Page: set the title\n\nfixed: title"
    summary = "switched to a stacked area chart, set the title and added Profit to the tooltips of the visual"
    subject, _, body = nodes._commit_message("Sales by Category", summary, ["fixed: x"]).partition("\n\n")
    assert len(subject) <= 72 and subject.endswith("…")
    assert body == f"{summary}\nfixed: x"


async def _healthy(_pid, _measures):
    """A model engine that finds every measure valid."""

    return {}


def test_a_desktop_that_stops_answering_is_reopened_before_the_next_page(book1_sheets_twb, tmp_path, monkeypatch,
                                                                         scripted_agent_chat, first_pass_without):
    """Desktop faked: its reload fails (as when it hung "loading project"). The review goes on
    without a picture, and Desktop is reopened on the files before the run moves on."""

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    kpi = "Key Performance Indicators"
    first_pass_without(titles=[kpi])
    pids, opened = iter(range(100, 200)), []

    def reload(_pid):
        raise nodes.bridge.BridgeError("powerbi-desktop reload timed out after 300s")

    for name, fake in {"available": lambda: True, "open_report": lambda _pbip: opened.append(next(pids)) or opened[-1],
                       "reload": reload, "close": lambda _pid: None}.items():
        monkeypatch.setattr(nodes.bridge, name, fake)
    monkeypatch.setattr(nodes, "eula_accepted", lambda: True)

    async def no_data(_pid):
        return None

    monkeypatch.setattr(nodes, "load_data", no_data)
    monkeypatch.setattr(nodes, "broken_measures", _healthy)
    monkeypatch.setattr(nodes, "_data_facts", lambda _pid, _project, pages=None: ({}, None))
    monkeypatch.setattr(nodes.pictures, "judge_page", lambda *a, **k: nodes.pictures.PageJudgement(score=5))
    refs = tmp_path / "refs"
    (refs / kpi).mkdir(parents=True)
    (refs / kpi / "view.png").write_bytes(b"")
    chat = scripted_agent_chat(scripts=[[
        ("read_visual", {"visual": kpi}),
        ("write_visual", lambda r: {"visual": kpi, "content": _edit(r[-1], _title("Executive Overview - Profitability"))}),
        "CHANGED: set the title",
    ]])
    context = MigrationContext(chat_model=chat, refine=True, reference_images=str(refs),
                               max_refine_items=1, max_translation_attempts=1)

    visited, state = _run(book1_sheets_twb, tmp_path / "out", context)

    assert visited[visited.index("pick_item"):] == [
        "pick_item", "fix_item", "review_item", "sync_desktop", "finalize_refine",
    ]
    assert opened == [100, 101]
    assert [(o.page, o.outcome) for o in state.refine_log] == [(kpi, "accepted")]  # the checks decided
    assert any("it is reopened before the next page" in i.message for i in state.issues)
