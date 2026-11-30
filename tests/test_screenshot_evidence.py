"""What a screenshot may be trusted for: only a page that has stopped changing is judged, and the
judge and the review are told which visuals have no data, from the model engine rather than the
picture."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from PIL import Image

from t2pbi.desktop import capture
from t2pbi.fidelity.data import DATA_CHECK, data_facts, visual_query
from t2pbi.fidelity.expectations import SheetExpectation
from t2pbi.fidelity.project import Page, Project, Visual
from t2pbi.fidelity.visual import judge_sheet
from t2pbi.refine import pictures
from t2pbi.refine.review import judge_verdict
from t2pbi.refine.worklist import Problem, ProblemSource, WorkItem, build_work_list


def _png(path: Path, changed_columns: int = 0, size: tuple[int, int] = (100, 100)) -> Path:
    """A white image with its first ``changed_columns`` columns black (that share of pixels differs)."""

    image = Image.new("L", size, 255)
    for x in range(changed_columns):
        for y in range(size[1]):
            image.putpixel((x, y), 0)
    image.save(path)
    return path


class FakePage:
    """bridge.screenshot_page writing a given sequence of frames (columns changed per capture)."""

    def __init__(self, frames: list[int]) -> None:
        self.frames = frames
        self.calls = 0

    def __call__(self, pid: int, page_id: str, out: Path, scale: float = 1.0) -> Path:
        frame = self.frames[min(self.calls, len(self.frames) - 1)]
        self.calls += 1
        return _png(out, frame)


def test_changed_share_counts_visibly_different_pixels(tmp_path):
    a, b = _png(tmp_path / "a.png"), _png(tmp_path / "b.png", changed_columns=3)
    assert capture.changed_share(a, a) == 0
    assert capture.changed_share(a, b) == pytest.approx(0.03)
    assert capture.changed_share(a, _png(tmp_path / "c.png", size=(50, 50))) == 1.0


def test_a_still_page_is_settled_on_its_second_capture(tmp_path, monkeypatch):
    fake = FakePage([0, 0])
    monkeypatch.setattr(capture.bridge, "screenshot_page", fake)

    shot = capture.capture_settled(1, "p", tmp_path / "page.png")

    assert (shot.settled, shot.shots, fake.calls) == (True, 2, 2)
    assert [p.name for p in tmp_path.iterdir()] == ["page.png"]  # the previous capture is cleaned up


def test_a_page_still_drawing_is_captured_until_it_stops(tmp_path, monkeypatch):
    # A map: tiles arrive (0 -> 40 -> 70 columns changed), then it holds still.
    monkeypatch.setattr(capture.bridge, "screenshot_page", FakePage([0, 40, 70, 70]))

    shot = capture.capture_settled(1, "p", tmp_path / "page.png")

    assert (shot.settled, shot.shots) == (True, 4)
    assert capture.changed_share(shot.path, _png(tmp_path / "final.png", 70)) == 0  # the settled frame is kept


def test_a_page_that_never_stops_is_unsettled_not_judged(tmp_path, monkeypatch):
    monkeypatch.setattr(capture.bridge, "screenshot_page", FakePage([0, 20, 5, 30, 10, 25, 15]))

    shot = capture.capture_settled(1, "p", tmp_path / "page.png")

    assert (shot.settled, shot.shots) == (False, capture.MAX_SHOTS)
    assert shot.change > capture.SETTLED_CHANGE and "never stopped changing" in shot.unsettled_reason

    monkeypatch.setattr(pictures, "capture_settled", lambda *a, **k: shot)
    monkeypatch.setattr(pictures, "judge_sheet", lambda *a, **k: pytest.fail("an unsettled picture was judged"))
    judged = pictures.judge_page(object(), 1, "p", SheetExpectation(name="Map"), [], tmp_path / "x.png")
    assert judged.score is None and "never stopped changing" in judged.error


# --- Data facts ----------------------------------------------------------------------------------

def _column(table: str, name: str) -> dict:
    return {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}


def _measure(table: str, name: str) -> dict:
    return {"Measure": {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}


def _sum(table: str, name: str) -> dict:
    return {"Aggregation": {"Expression": _column(table, name), "Function": 0}}


MAP = Visual(name="v1", visual_type="azureMap", title="profit ratio by geography",
             roles={"Category": [_column("Orders", "State/Province")], "Size": [_measure("Orders", "profit ratio")]})
BARS = Visual(name="v2", visual_type="barChart", title=None,
              roles={"Category": [_column("Orders", "Category")], "Y": [_sum("Orders", "Sales")]})
SLICER = Visual(name="v3", visual_type="slicer", title="Region", roles={"Values": [_column("Orders", "Region")]})
TEXT = Visual(name="v4", visual_type="textbox", title="Note")
PROJECT = Project(
    pages=[Page("p1", "Overview", None, None, [MAP, BARS, SLICER, TEXT]), Page("p2", "Other", None, None, [BARS])],
    measures={"profit ratio": ("Orders", "BLANK()")},
)


def test_a_visuals_query_counts_its_non_blank_groups_per_value():
    planned = visual_query(MAP)
    assert planned.dax == (
        "EVALUATE ROW(\"v0\", COUNTROWS(SUMMARIZECOLUMNS('Orders'[State/Province], \"x\", 'Orders'[profit ratio])))"
    )
    assert planned.groups == ["State/Province"] and planned.values == [("profit ratio", "'Orders'[profit ratio]")]
    assert visual_query(SLICER).dax == "EVALUATE ROW(\"v0\", COUNTROWS(SUMMARIZECOLUMNS('Orders'[Region])))"
    assert visual_query(TEXT) is None


def test_visuals_without_data_become_facts_and_unqueryable_ones_are_skipped():
    answers = {
        "profit ratio": [{"v0": ""}],  # COUNTROWS of an empty table is blank
        "Sales": [{"v0": "4"}],
        "Region": RuntimeError("Query (1, 1) column not found"),
    }

    async def query(dax: str) -> list[dict[str, str]]:
        answer = next(a for key, a in answers.items() if key in dax)
        if isinstance(answer, Exception):
            raise answer
        return answer

    facts = asyncio.run(data_facts(PROJECT, query))

    assert [(f.page, f.check) for f in facts] == [
        ("Overview", f"{DATA_CHECK}visual 'profit ratio by geography' value[profit ratio]"),
    ]
    assert facts[0].key == "Overview::data: visual 'profit ratio by geography' value[profit ratio]"
    assert "blank for every State/Province" in facts[0].detail
    assert "placeholder (BLANK())" in facts[0].detail  # it says why
    assert asyncio.run(data_facts(PROJECT, query, pages=["Other"])) == []


def test_the_judge_is_told_the_data_facts(tmp_path, fake_chat):
    png = _png(tmp_path / "page.png")
    chat = fake_chat('{"criteria": {}, "score": 3, "summary": "empty map"}')

    judge_sheet(chat, SheetExpectation(name="Map"), [png], png, ["Visual 'Map' shows no data for profit ratio."])

    texts = [block["text"] for block in chat.prompts[-1] if block["type"] == "text"]
    assert "trust them over the picture" in texts[-1] and "- Visual 'Map' shows no data for profit ratio." in texts[-1]


# --- Work list and review ------------------------------------------------------------------------

FACT = "Overview::data: visual 'Map' value[profit ratio]"


def test_a_visual_without_data_is_work_for_its_page():
    items = build_work_list([], [], PROJECT, data_facts={FACT: "Visual 'Map' shows no data."})
    assert [(i.page, [(p.source, p.check) for p in i.problems]) for i in items] == [
        ("Overview", [(ProblemSource.DATA, "data: visual 'Map' value[profit ratio]")]),
    ]


def test_the_review_counts_data_facts_like_checks():
    item = WorkItem(page="Overview", problems=[
        Problem(source=ProblemSource.DATA, check="data: visual 'Map' value[profit ratio]", detail="")])
    other = "Overview::data: visual 'Bars' value[SUM(Sales)]"

    fixed = judge_verdict(item, {FACT: "no data"}, {})
    assert fixed.accepted and fixed.fixed == [FACT]

    emptied = judge_verdict(item, {FACT: "no data"}, {other: "no data"})
    assert not emptied.accepted and any("now failing" in r and "Bars" in r for r in emptied.reasons)
