"""The visual judge (refine.judge): a page's elements, what the judge is told, how its answer
becomes findings keyed for reconcile, and what the exact checks already measure."""

from __future__ import annotations

import dataclasses
import json
import threading
from pathlib import Path

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

from t2pbi.fidelity import read_project
from t2pbi.fidelity.project import Visual
from t2pbi.graph import MigrationContext, migrate
from t2pbi.ingest import load_workbook
from t2pbi.llm import NoAnswerChat
from t2pbi.llm.breaker import LLMBreaker
from t2pbi.parse import parse_workbook
from t2pbi.refine import judge
from t2pbi.refine.facts import tableau_facts
from t2pbi.refine.judge import (
    SYSTEM_PROMPT,
    Element,
    Inventory,
    JudgeInputs,
    build_messages,
    drop_covered,
    inventory,
    judge_all,
    parse_judgement,
)
from t2pbi.refine.problems import judge_key

BOOK1 = Path(__file__).resolve().parents[1] / "samples" / "Book1" / "Book1.twb"
DASHBOARD = "Executive Overview"
TOOLTIP = "Tooltip: Profit Ratio by City"


@pytest.fixture(scope="module")
def book1(tmp_path_factory):
    out = tmp_path_factory.mktemp("book1")
    migrate(BOOK1, out, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    return parse_workbook(load_workbook(BOOK1)), read_project(out)


# --------------------------------------------------------------------------------------------
# The page's elements
# --------------------------------------------------------------------------------------------


def test_a_dashboards_elements_are_its_sheets_and_filter_cards_each_with_its_visual(book1):
    workbook, project = book1

    inv = inventory(workbook, project.page(DASHBOARD), DASHBOARD)

    by_id = {e.id: e for e in inv.elements}
    assert inv.kind == "dashboard" and set(by_id) == {
        "sheet 'Key Performance Indicators'", "sheet 'profit ratio by geography'", "sheet 'Sales by segment'",
        "sheet 'Sales by Category'", "filter 'Country/Region'", "filter 'Order Date'", "filter 'profit ratio'",
    }
    assert by_id["sheet 'Sales by Category'"].visual.sheet == "Sales by Category"  # by its annotation
    assert by_id["filter 'Order Date'"].visual.visual_type == "slicer"  # by the slicer on its field
    assert by_id["filter 'profit ratio'"].visual is None  # a card on a measure: no slicer for it
    assert inv.extras == []


def test_without_annotations_a_sheet_is_found_by_its_title(book1):
    workbook, project = book1
    page = project.page(DASHBOARD)
    bare = dataclasses.replace(page, visuals=[dataclasses.replace(v, sheet=None) for v in page.visuals])

    by_id = {e.id: e for e in inventory(workbook, bare, DASHBOARD).elements}

    assert by_id["sheet 'Sales by Category'"].visual.title == "Sales by Category"


def test_a_worksheets_page_is_one_element_so_a_difference_cant_move_between_two(book1):
    workbook, project = book1

    inv = inventory(workbook, project.page(TOOLTIP), TOOLTIP)

    assert (inv.kind, inv.ids) == ("tooltip", ["page"])
    assert inv.elements[0].visual.visual_type == "clusteredBarChart" and inv.extras == []


def test_the_tableau_facts_carry_what_the_judge_compares(book1):
    workbook, _ = book1

    facts = tableau_facts(workbook, DASHBOARD)

    layout = {row["element"]: row for row in facts["layout"]}  # where each element sits, in % of the dashboard
    assert {"sheet 'Sales by Category'", "filter 'Order Date'"} <= set(layout)
    assert all(0 <= layout["sheet 'Sales by Category'"][k] <= 100 for k in ("x", "y", "w", "h"))
    assert facts["sheets_shown_here"]["Sales by Category"]["mark"] == "Area"
    assert "colours" in facts["sheets_shown_here"]["Sales by Category"]  # its palette, to compare colours


# --------------------------------------------------------------------------------------------
# What the judge is told
# --------------------------------------------------------------------------------------------


def _inputs(tmp_path: Path, page: str, inv: Inventory, **more) -> JudgeInputs:
    png = tmp_path / f"{page}.png"
    png.write_bytes(b"")
    return JudgeInputs(page=page, page_id=page, tableau_images=[png], tableau={"sheet": page}, inventory=inv,
                       powerbi_image=png, powerbi={"page": page}, **more)


def _page(id_: str = "page") -> Inventory:
    return Inventory("worksheet", [Element(id_, "the worksheet", None)], [])


def test_the_judge_is_told_the_unchanging_parts_first(tmp_path):
    """The same system prompt for every page and round, then the Tableau side in a message of its
    own (the same at every look at the page), then the Power BI page and what is known. Azure
    reads from its cache only whole messages seen before at a request's start (DEVLOG
    2026-12-10), so a later look at the page reads the Tableau side from it."""

    previous = {judge_key("A", "page", "colour"): (2, "one colour")}
    first = build_messages(_inputs(tmp_path, "A", _page(), known={"A::title": "got 'x'"}, previous=previous))
    later = build_messages(_inputs(tmp_path, "A", _page(), intent="Compare sales.", known={}, previous={}))
    other = build_messages(_inputs(tmp_path, "B", _page()))

    assert [m.type for m in first] == ["system", "human", "human"]
    assert first[0].content == other[0].content == SYSTEM_PROMPT
    assert first[1].content == later[1].content  # the Tableau side, the same at every look
    tableau, powerbi = first[1].content, first[2].content
    assert [b["type"] for b in tableau].count("image_url") == 1 and tableau[-1]["text"].startswith(
        "The Tableau original, from its workbook")
    kinds = [b["type"] for b in powerbi]
    text = [(i, b["text"]) for i, b in enumerate(powerbi) if b["type"] == "text"]
    known = next(i for i, t in text if t.startswith("Already on the problem list"))
    earlier = next(i for i, t in text if t.startswith("Your earlier findings"))
    assert kinds.index("image_url") < known < earlier
    assert "- title: got 'x'" in powerbi[known]["text"] and "- E1: page colour (severity 2): one colour" in powerbi[earlier]["text"]
    assert later[2].content[0]["text"] == "What you said the page is for, last time: Compare sales."


# --------------------------------------------------------------------------------------------
# From its answer to findings
# --------------------------------------------------------------------------------------------

DASH = Inventory("dashboard", [Element("sheet 'A'", "the sheet 'A'", None), Element("filter 'R'", "a filter card", None)], [])


def _answer(**fields) -> str:
    return json.dumps({"intent": "Follow sales.", "score": 7, "summary": "close", **fields})


def test_an_answer_becomes_findings_keyed_by_element_and_aspect():
    judged = parse_judgement(_answer(findings=[
        {"element": "sheet 'A'", "aspect": "colour", "severity": 2, "note": "no split"},
        {"element": "sheet 'A'", "aspect": "colour", "severity": 3, "note": "grey"},  # the same key: merged
        {"element": "the KPI card", "aspect": "layout", "severity": "S3", "note": "too small"},  # not an element
        {"element": "filter 'R'", "aspect": "filters", "severity": 0, "note": "missing"},  # S0 is code's
        {"element": "sheet 'A'", "aspect": "sparkle", "severity": 2, "note": "?"},
        {"element": "sheet 'A'", "aspect": "title", "severity": "high", "note": "?"},
    ]), "D", DASH)

    assert judged.score == 7 and judged.intent == "Follow sales."
    assert judged.found == {
        "D::judge: sheet 'A' colour": (2, "no split; grey"),  # the more severe rating, both notes
        "D::judge: page layout": (3, "the KPI card: too small"),
        "D::judge: filter 'R' filters": (1, "missing"),
    }
    assert len(judged.dropped) == 2 and judged.error is None


def test_earlier_findings_are_confirmed_or_cleared_by_their_key():
    """Still there: its key, at the more severe of its two ratings (the owner's decision: a
    problem made worse shows). Gone: not found. Not answered: carried over."""

    worse, better, fixed, silent = (judge_key("D", "sheet 'A'", a) for a in ("colour", "sort", "title", "axis"))
    previous = {worse: (3, "grey"), better: (2, "reversed"), fixed: (4, "no title"), silent: (4, "no axis title")}

    judged = parse_judgement(_answer(previous=[
        {"key": worse, "still": True, "severity": 1, "note": "the split is gone entirely"},
        {"key": better, "still": True, "severity": 4, "note": "mostly fine"},
        {"key": fixed, "still": False, "note": "titled now"},
        {"key": "D::judge: page made-up", "still": True},
    ]), "D", DASH, previous)

    assert judged.found == {worse: (1, "the split is gone entirely"), better: (2, "mostly fine")}
    assert judged.unanswered == [silent]
    assert any("made-up" in d for d in judged.dropped)


def test_an_earlier_finding_is_recognized_by_its_reference_or_its_line_echoed_back():
    """The first real run's judge answered with the whole line it was shown, "<key> (severity 2):
    <note>"; matched exactly, every answer was dropped, and nothing it fixed was ever resolved."""

    colour, sort, title = (judge_key("D", "sheet 'A'", a) for a in ("colour", "sort", "title"))
    previous = {colour: (2, "grey"), sort: (3, "reversed"), title: (4, "no title")}

    judged = parse_judgement(_answer(previous=[
        {"ref": "E1", "still": True, "note": "still grey"},
        {"key": f"{sort} (severity 3): reversed", "still": False},
        {"key": "sheet 'A' title (severity 4)", "still": True},
    ]), "D", DASH, previous)

    assert judged.found == {colour: (2, "still grey"), title: (4, "no title")} and judged.unanswered == []
    assert judged.dropped == []


def test_an_answer_without_json_or_a_score_is_no_judgement():
    assert parse_judgement("I think it looks fine.", "D", DASH).error.startswith("unreadable judgement")
    assert parse_judgement(json.dumps({"findings": []}), "D", DASH).error.startswith("the judgement has no score")


# --------------------------------------------------------------------------------------------
# What the exact checks already measure
# --------------------------------------------------------------------------------------------


def test_a_finding_an_exact_check_measures_on_a_worksheets_page_is_dropped():
    found = {judge_key("P", "page", "fields"): (2, "by day"), judge_key("P", "page", "axis"): (4, "no title"),
             judge_key("P", "page", "title"): (4, "other text")}

    kept, dropped = drop_covered(found, "P", _page(), ["P::fields[Order Date:month]", "Q::title"])

    assert list(kept) == ["P::judge: page axis", "P::judge: page title"]  # Q's title isn't P's
    assert dropped == ["P::judge: page fields: already measured by the check 'fields[Order Date:month]'"]


def test_on_a_dashboard_only_the_elements_own_checks_count():
    chart = Visual(name="v1", visual_type="areaChart", title="A chart")
    inv = Inventory("dashboard", [Element("sheet 'A'", "", chart), Element("sheet 'B'", "", None),
                                  Element("filter 'Region'", "", None)], [])
    found = {judge_key("D", e, a): (2, "") for e, a in (
        ("sheet 'A'", "chart_type"), ("sheet 'A'", "values"), ("sheet 'B'", "chart_type"),
        ("filter 'Region'", "filters"), ("page", "missing"))}

    kept, dropped = drop_covered(found, "D", inv, [
        "D::visual 'A': visual-type", "D::data: visual 'A chart' value[Sales]", "D::slicer[Region]"])

    assert list(kept) == ["D::judge: sheet 'B' chart_type", "D::judge: page missing"]
    assert len(dropped) == 3


# --------------------------------------------------------------------------------------------
# Layout is the layout stage's (DEVLOG 2026-12-09)
# --------------------------------------------------------------------------------------------

SURVEY = Visual(name="t1", visual_type="tableEx", title="Job Satisfaction", sheet="Job Satisfaction")
PARKED = Visual(name="t2", visual_type="barChart", title="Hidden", sheet="Swapped", hidden=True)
EMPTY = Visual(name="t3", visual_type="barChart", title="Empty", sheet="Empty")
LAYOUT_DASH = Inventory("dashboard", [Element("sheet 'Job Satisfaction'", "", SURVEY), Element("sheet 'Swapped'", "", PARKED),
                                      Element("sheet 'Empty'", "", EMPTY), Element("sheet 'Gone'", "", None)], [])


def test_the_judge_is_told_which_visuals_are_shown_have_data_and_fail_a_layout_check(tmp_path):
    inputs = _inputs(tmp_path, "viz", LAYOUT_DASH, counts={"t1": 1, "t3": 0},
                     layout={"viz::layout: visual 'Job Satisfaction' too-small": "tableEx is 268 x 49: too small"})

    assert judge.element_facts(inputs) == [
        ("- sheet 'Job Satisfaction': visual t1 (tableEx, 'Job Satisfaction'), shown, has data (1 group(s)); "
         "layout: tableEx is 268 x 49: too small"),
        "- sheet 'Swapped': visual t2 (barChart, 'Hidden'), hidden, data not known",
        "- sheet 'Empty': visual t3 (barChart, 'Empty'), shown, no data",
        "- sheet 'Gone': none found",
    ]
    text = " ".join(b["text"] for m in build_messages(inputs)[1:] for b in m.content if b["type"] == "text")
    assert "shown, has data (1 group(s))" in text
    assert "is there, so it isn't \"missing\"" in SYSTEM_PROMPT


def test_missing_on_a_visual_that_is_shown_and_has_data_is_readability():
    """The first HR runs: tables too short to show a row were "missing", S1. Code relabels it when
    the visual is there: shown, with data; hidden, empty or not found stays missing."""

    found = {judge_key("viz", e, "missing"): (1, "no rows") for e in
             ("sheet 'Job Satisfaction'", "sheet 'Swapped'", "sheet 'Empty'", "sheet 'Gone'")}
    found[judge_key("viz", "sheet 'Job Satisfaction'", "readability")] = (3, "small text")

    kept, notes = judge.relabel_missing(found, "viz", LAYOUT_DASH, {"t1": 1, "t3": 0})

    assert kept == {
        "viz::judge: sheet 'Job Satisfaction' readability": (2, "no rows; small text"),  # the more severe, S2 at most
        "viz::judge: sheet 'Swapped' missing": (1, "no rows"),
        "viz::judge: sheet 'Empty' missing": (1, "no rows"),
        "viz::judge: sheet 'Gone' missing": (1, "no rows"),
    }
    assert notes == [("viz::judge: sheet 'Job Satisfaction' missing: relabelled readability: its visual t1 is shown "
                      "and has data (1 group(s))")]


def test_readability_is_the_layout_stages_where_it_looked_or_a_layout_check_measures_it():
    found = {judge_key("viz", "sheet 'Job Satisfaction'", "readability"): (2, "cut"),
             judge_key("viz", "sheet 'Empty'", "readability"): (3, "small"),
             judge_key("viz", "page", "readability"): (4, "crowded")}

    kept, dropped = drop_covered(found, "viz", LAYOUT_DASH, ["viz::layout: visual 'Job Satisfaction' too-small"])
    assert list(kept) == ["viz::judge: sheet 'Empty' readability", "viz::judge: page readability"]
    assert dropped == [("viz::judge: sheet 'Job Satisfaction' readability: already measured by the check "
                        "'layout: visual 'Job Satisfaction' too-small'")]

    kept, dropped = drop_covered(found, "viz", LAYOUT_DASH, [], layout_owned=True)
    assert kept == {} and all("the layout stage looked at the page" in d for d in dropped)


# --------------------------------------------------------------------------------------------
# Two pages at a time, the run's callbacks watching
# --------------------------------------------------------------------------------------------


class _Answers(BaseChatModel):
    """A real chat model, so it reports to the run's callbacks; answers every call with ``text``."""

    text: str = "{}"

    @property
    def _llm_type(self) -> str:
        return "answers"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.text))])


class _Starts(BaseCallbackHandler):
    def __init__(self) -> None:
        self.threads: list[int] = []

    def on_chat_model_start(self, serialized, messages, **kwargs) -> None:
        self.threads.append(threading.get_ident())


def test_the_runs_callbacks_see_every_call_made_in_parallel(tmp_path):
    pages = [_inputs(tmp_path, name, _page()) for name in ("A", "B", "C")]
    starts = _Starts()

    judged = RunnableLambda(lambda _: judge_all(_Answers(text=_answer()), pages)).invoke(None, {"callbacks": [starts]})

    assert [j.score for j in judged] == [7, 7, 7] and len(starts.threads) == 3


def test_an_llm_that_stops_answering_trips_the_breaker_from_the_judges_calls(tmp_path, monkeypatch, unavailable_chat):
    monkeypatch.setattr(judge, "JUDGE_WORKERS", 1)  # one at a time: the count is exact
    pages = [_inputs(tmp_path, name, _page()) for name in ("A", "B", "C")]
    breaker, chat = LLMBreaker(), unavailable_chat()

    judged = RunnableLambda(lambda _: judge_all(chat, pages)).invoke(None, {"callbacks": [breaker]})

    assert breaker.reason is not None and chat.calls == 2  # the third never reached the model
    assert all(j.score is None and j.error for j in judged)
