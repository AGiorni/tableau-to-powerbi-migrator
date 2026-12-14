"""What a screenshot may be trusted for: only a page that has stopped changing is judged, and the
judge and the review are told which visuals have no data, from the model engine rather than the
picture."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Self

import pytest
from PIL import Image

from t2pbi.desktop import capture, session
from t2pbi.desktop.engine import QueryLife, query_references
from t2pbi.fidelity.data import DATA_CHECK, data_facts, visual_query
from t2pbi.fidelity.expectations import SheetExpectation
from t2pbi.fidelity.project import Page, Project, Visual
from t2pbi.fidelity.visual import judge_sheet
from t2pbi.refine import pictures
from t2pbi.refine.problems import ProblemSource, findings, reconcile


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
    assert shot.change > capture.SETTLED_CHANGE and "never stopped changing" in shot.reason

    why = pictures.judgeable(shot)  # not judged: it would score at random
    assert why is not None and "never stopped changing" in why


# --- Waiting for a page's own visuals (DEVLOG 2026-12-08) ------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class ClockedPage(FakePage):
    """A snapshot that takes ``seconds`` on the clock (about 4.5 s for a page that loads)."""

    def __init__(self, frames: list[int], clock: Clock, seconds: float = 4.5) -> None:
        super().__init__(frames)
        self.clock, self.seconds = clock, seconds

    def __call__(self, pid: int, page_id: str, out: Path, scale: float = 1.0) -> Path:
        self.clock.now += self.seconds
        return super().__call__(pid, page_id, out, scale)


class FakeWatch:
    """The engine as polled every 2 s: each scripted query (DAX text, start, end) runs on the clock."""

    def __init__(self, clock: Clock, queries: list[tuple[str, float, float]] = (), available: bool = True) -> None:
        self.clock, self.queries, self.available, self.polls = clock, list(queries), available, 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def fresh_poll(self, after: float) -> bool:
        self.clock.now = max(self.clock.now, after) + 2.0
        self.polls += 1
        return self.available

    def lives(self) -> list[QueryLife]:
        now = self.clock.now
        return [QueryLife(spid=str(i), text=text, refs=query_references(text), started=start, last_seen=min(now, end),
                          elapsed=min(now, end) - start, ended=now >= end)
                for i, (text, start, end) in enumerate(self.queries) if start <= now]

    def running(self) -> list[QueryLife]:
        return [life for life in self.lives() if not life.ended]


def _card(measure: str, title: str | None = None) -> Visual:
    return Visual(name=f"v_{measure}", visual_type="card", title=title, roles={"Values": [_measure("Orders", measure)]})


def _ask(measure: str) -> str:
    return f"EVALUATE ROW(\"{measure}\", 'Orders'[{measure}])"


def _capturer(tmp_path: Path, clock: Clock, watch: FakeWatch, **kwargs) -> session.PageCapturer:
    return session.PageCapturer(1, tmp_path / "B.pbip", tmp_path / "work", watch=lambda pid: watch, clock=clock, **kwargs)


def _slow_page() -> Page:
    return Page(name="p", display_name="Sixty", page_type=None, visibility=None,
                visuals=[_card("Slow C", "Sixty"), _card("Quick")])


def test_a_page_whose_visuals_are_quick_is_captured_without_waiting(tmp_path, monkeypatch):
    clock = Clock()
    page = ClockedPage([0, 0], clock)
    monkeypatch.setattr(capture.bridge, "screenshot_page", page)
    watch = FakeWatch(clock, [(_ask("Quick"), 1.0, 2.0)])

    with _capturer(tmp_path, clock, watch) as capturer:
        shot = capturer.capture(_slow_page(), tmp_path / "page.png")

    assert (shot.settled, shot.load_times, watch.polls) == (True, (), 1)
    assert page.calls == 3  # the draw, then two captures that agree


def test_a_slow_visual_is_waited_for_then_captured_with_its_load_time(tmp_path, monkeypatch):
    """A 60 s card: its query keeps running after the first draw (which shows a spinner), the page
    waits for it, then Desktop draws the cached value; the card's load time is reported."""

    clock = Clock()
    page = ClockedPage([3, 60, 60], clock)  # a spinner, then the value
    monkeypatch.setattr(capture.bridge, "screenshot_page", page)
    watch = FakeWatch(clock, [(_ask("Slow C"), 1.0, 61.0), (_ask("Quick"), 1.0, 2.0)])

    with _capturer(tmp_path, clock, watch) as capturer:
        shot = capturer.capture(_slow_page(), tmp_path / "page.png")

    assert shot.settled and shot.loading == []
    assert shot.load_times == (capture.VisualLoad("Sixty", "card", 60.0, True),)  # the quick card isn't listed
    assert 61 <= clock.now < 75  # it waited for the query, not for the limit
    assert capture.changed_share(shot.path, _png(tmp_path / "value.png", 60)) == 0
    assert shot.load_times[0].describe() == "its query took about 60 s in Desktop's model engine"


def test_a_visual_still_loading_after_the_limit_is_captured_anyway(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(capture.bridge, "screenshot_page", ClockedPage([3, 3, 3], clock))
    watch = FakeWatch(clock, [(_ask("Slow C"), 1.0, 1000.0)])

    with _capturer(tmp_path, clock, watch, page_wait=180) as capturer:
        shot = capturer.capture(_slow_page(), tmp_path / "page.png")

    assert shot.settled and shot.loading == ["Sixty"]  # judged, with the judge told
    assert 180 <= clock.now < 195  # the page's own limit, then captured
    assert "still loading after" in shot.load_times[0].describe()


def test_another_pages_query_doesnt_hold_a_page_up(tmp_path, monkeypatch):
    """A leftover from a page given up on, or a query Desktop sent again by itself."""

    clock = Clock()
    monkeypatch.setattr(capture.bridge, "screenshot_page", ClockedPage([0, 0], clock))
    watch = FakeWatch(clock, [(_ask("Slow E"), -50.0, 1000.0)])

    with _capturer(tmp_path, clock, watch) as capturer:
        shot = capturer.capture(_slow_page(), tmp_path / "page.png")

    assert (shot.settled, shot.load_times, watch.polls) == (True, (), 1)
    assert clock.now < 20


def test_without_the_engine_a_page_goes_by_its_pixels(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(capture.bridge, "screenshot_page", ClockedPage([0, 0], clock))
    watch = FakeWatch(clock, [(_ask("Slow C"), 1.0, 1000.0)], available=False)

    with _capturer(tmp_path, clock, watch) as capturer:
        shot = capturer.capture(_slow_page(), tmp_path / "page.png")

    assert (shot.settled, shot.load_times, watch.polls) == (True, (), 0)


def test_a_page_that_keeps_moving_is_captured_in_a_desktop_opened_on_it(tmp_path, monkeypatch):
    """A snapshot in the run's Desktop loads the page afresh each time, so a map never holds still
    there. A copy of the project, opening on that page, is opened in a Desktop of its own, its data
    loaded and its engine watched, the page captured there, and that Desktop closed."""

    project = _project(tmp_path / "out")
    calls: list[str] = []
    moving = capture.Capture(tmp_path / "x.png", settled=False, shots=5, change=0.1, reason="kept moving")
    settled = capture.Capture(tmp_path / "x.png", settled=True, shots=2, change=0.0)

    def capture_settled(pid, page_id, out, **kwargs):
        calls.append(f"capture {pid}")
        return moving if pid == 1 else settled

    def open_report(pbip):
        calls.append("open")
        meta = json.loads(next(pbip.parent.glob("*.Report/definition/pages/pages.json")).read_text(encoding="utf-8"))
        assert meta["activePageName"] == "p2"
        assert sorted(item.name for item in pbip.parent.iterdir()) == ["B.Report", "B.SemanticModel", "B.pbip"]
        return 2

    async def load_data(pid):
        calls.append(f"load {pid}")

    def watch(pid):
        calls.append(f"watch {pid}")
        return FakeWatch(Clock(), available=False)

    monkeypatch.setattr(session, "capture_settled", capture_settled)
    monkeypatch.setattr(session.bridge, "screenshot_page", lambda *a, **k: None)
    monkeypatch.setattr(session.bridge, "open_report", open_report)
    monkeypatch.setattr(session.bridge, "close", lambda pid: calls.append(f"close {pid}"))
    monkeypatch.setattr(session, "load_data", load_data)
    map_page = Page(name="p2", display_name="Map", page_type=None, visibility=None)

    with session.PageCapturer(1, project, tmp_path / "work", watch=watch) as capturer:
        shot = capturer.capture(map_page, tmp_path / "x.png")

    assert (shot.settled, shot.own_desktop) == (True, True)
    assert calls == ["watch 1", "capture 1", "open", "load 2", "watch 2", "capture 2", "close 2"]
    original = json.loads((project.parent / "B.Report/definition/pages/pages.json").read_text(encoding="utf-8"))
    assert original["activePageName"] == "p1"  # the run's project is untouched

    def failing(pid, page_id, out, **kwargs):
        if pid == 2:
            raise session.bridge.BridgeError("capture failed")
        return moving

    calls.clear()
    monkeypatch.setattr(session, "capture_settled", failing)
    with session.PageCapturer(1, project, tmp_path / "work", watch=watch) as capturer, \
            pytest.raises(session.bridge.BridgeError):
        capturer.capture(map_page, tmp_path / "x.png")
    assert calls[-1] == "close 2"  # its Desktop is closed whatever happens


def _project(folder: Path) -> Path:
    """A project folder as a refinement run leaves it: the project, its git history, the run's work
    files and unpacked data beside it."""

    pages = folder / "B.Report" / "definition" / "pages"
    pages.mkdir(parents=True)
    (pages / "pages.json").write_text(json.dumps({"pageOrder": ["p1", "p2"], "activePageName": "p1"}), encoding="utf-8")
    (folder / "B.Report" / ".pbi").mkdir()
    (folder / "B.SemanticModel" / "definition").mkdir(parents=True)
    for extra in (".git", ".refine", "data"):
        (folder / extra).mkdir()
    pbip = folder / "B.pbip"
    pbip.write_text("{}", encoding="utf-8")
    return pbip


def test_the_judge_is_told_which_visuals_were_still_loading(tmp_path, fake_chat):
    from t2pbi.refine.judge import Element, Inventory, JudgeInputs, build_messages

    png = _png(tmp_path / "page.png")
    shot = capture.Capture(png, settled=True, shots=2, change=0.0,
                           load_times=(capture.VisualLoad("Sixty", "card", 180.0, False),))
    page = Inventory("worksheet", [Element("page", "the worksheet 'Sixty'", None)], [])

    told = build_messages(JudgeInputs(page="Sixty", page_id="p", tableau_images=[png], tableau={}, inventory=page,
                                      powerbi_image=png, powerbi={}, loading=shot.loading))

    texts = [block["text"] for message in told[1:] for block in message.content if block["type"] == "text"]
    assert shot.loading == ["Sixty"] and any("still loading" in t and "'Sixty'" in t for t in texts)
    # The corpus scorer's judge (fidelity.visual) is told too, and only when something was loading.
    chat = fake_chat('{"criteria": {}, "score": 8, "summary": "fine"}')
    judge_sheet(chat, SheetExpectation(name="Sixty"), [png], png, loading=shot.loading)
    assert any("still loading" in b["text"] for b in chat.prompts[-1] if b["type"] == "text")
    judge_sheet(chat, SheetExpectation(name="Sixty"), [png], png)
    assert not any("still loading" in b["text"] for b in chat.prompts[-1] if b["type"] == "text")


def test_a_page_whose_every_visual_was_still_loading_isnt_judged(tmp_path, monkeypatch):
    """Measured: told its only card was loading, the judge scored the page 10/10 with nothing to
    compare. A picture of nothing but spinners is evidence of nothing, like an unsettled one."""

    clock = Clock()
    monkeypatch.setattr(capture.bridge, "screenshot_page", ClockedPage([3, 3, 3], clock))
    only = Page(name="p", display_name="Long", page_type=None, visibility=None, visuals=[_card("Slow E", "Long")])
    with _capturer(tmp_path, clock, FakeWatch(clock, [(_ask("Slow E"), 1.0, 1000.0)]), page_wait=60) as capturer:
        shot = capturer.capture(only, tmp_path / "page.png")

    why = pictures.judgeable(shot)

    assert (shot.data_visuals, shot.loading) == (1, ["Long"])
    assert why is not None and "every visual on it was still loading" in why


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
    # The same queries give each visual's group count (the layout stage's rows of a table, and
    # the judge's "has data"); an unqueryable visual has none.
    from t2pbi.fidelity.data import visual_data

    counts = asyncio.run(visual_data(PROJECT, query)).counts
    assert counts == {"Overview::v1": 0, "Overview::v2": 4, "Other::v2": 4}


def test_the_judge_is_told_the_data_facts(tmp_path, fake_chat):
    png = _png(tmp_path / "page.png")
    chat = fake_chat('{"criteria": {}, "score": 3, "summary": "empty map"}')

    judge_sheet(chat, SheetExpectation(name="Map"), [png], png, ["Visual 'Map' shows no data for profit ratio."])

    texts = [block["text"] for block in chat.prompts[-1] if block["type"] == "text"]
    assert "trust them over the picture" in texts[-1] and "- Visual 'Map' shows no data for profit ratio." in texts[-1]


# --- The issue list -----------------------------------------------------------------------------

FACT = "Overview::data: visual 'Map' value[profit ratio]"


def test_a_visual_without_data_is_a_problem_on_its_page():
    found = findings(PROJECT, data={FACT: "Visual 'Map' shows no data."})
    assert [(p.key, p.source, p.level, p.severity) for p in found] == [(FACT, ProblemSource.DATA, "visual", 1)]


def test_data_facts_are_measured_again_like_checks():
    """A fact that is gone is resolved; another visual left without data is a new problem."""

    start, _ = reconcile([], findings(PROJECT, data={FACT: "no data"}), {"data"}, round_no=0)
    other = "Overview::data: visual 'Bars' value[SUM(Sales)]"

    _after, outcome = reconcile(start, findings(PROJECT, data={other: "no data"}), {"data"}, round_no=1, targets=[FACT])

    assert outcome.resolved == [FACT] and outcome.new == [other]
