"""Two runs with a Power BI Desktop each: every run must find, drive and close only its own.

The bridge CLI and the Authoring MCP are replaced by recordings of what they returned with two
Desktops open on two copies of Book1 (2026-11-30): same file name, same window title.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from t2pbi.desktop import bridge, modeling


class FakeBridge:
    """Pipes and ``status --pid`` answers over time; ``open`` reports the first Desktop it finds."""

    def __init__(self, before: set[int], after: set[int], states: dict[int, list[dict | None]],
                 launched: int, open_reports: int) -> None:
        self.pipes = [before, after]
        self.states = states
        self.launched = launched
        self.open_reports = open_reports
        self.asked: list[int] = []
        self.closed: list[int] = []
        self.shown: dict[int, list[str]] = {}  # dialogs each Desktop shows

    def bridge_pids(self) -> set[int]:
        return self.pipes.pop(0) if len(self.pipes) > 1 else self.pipes[0]

    def run(self, *args: str, timeout: float = 120.0) -> dict:
        if args[0] == "open":
            return {"status": "launched", "pid": self.open_reports,
                    "launched": {"launchedProcessId": self.launched}}
        assert args[:2] == ("status", "--pid"), args
        pid = int(args[2])
        self.asked.append(pid)
        answers = self.states[pid]
        state = answers.pop(0) if len(answers) > 1 else answers[0]
        if state is None:
            raise bridge.BridgeError("powerbi-desktop status: None: None")  # still starting
        return {"instances": [state]}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    def install(**kwargs) -> FakeBridge:
        fb = FakeBridge(**kwargs)
        monkeypatch.setattr(bridge, "bridge_pids", fb.bridge_pids)
        monkeypatch.setattr(bridge, "_run", fb.run)
        monkeypatch.setattr(bridge, "close", fb.closed.append)
        monkeypatch.setattr(bridge, "dialogs", lambda pid: fb.shown.get(pid, []))
        monkeypatch.setattr(bridge, "_POLL_SECONDS", 0.01)
        return fb
    return install


def _connected(pid: int, path: Path) -> dict:
    return {"pid": pid, "bridgeStatus": "connected", "currentFilePath": str(path)}


def test_a_run_finds_its_own_desktop_not_the_one_open_reports(fake, tmp_path):
    ours, theirs = tmp_path / "a" / "Book1.pbip", tmp_path / "b" / "Book1.pbip"
    for p in (ours, theirs):
        p.parent.mkdir()
        p.write_text("{}")
    fb = fake(
        before={100},  # another run's Desktop, open before ours was launched
        after={100, 200, 300},  # 200: a third run's, launched at the same time; 300: ours
        states={200: [_connected(200, theirs)], 300: [None, None, _connected(300, ours)]},
        launched=300,
        open_reports=100,  # the bridge CLI's answer: whichever Desktop it reached first
    )

    assert bridge.open_report(ours, timeout=30) == 300
    assert 100 not in fb.asked  # a Desktop that was already open is never a candidate
    assert fb.closed == []


def test_a_desktop_that_never_shows_the_project_is_closed_and_only_that_one(fake, tmp_path):
    ours, theirs = tmp_path / "a" / "Book1.pbip", tmp_path / "b" / "Book1.pbip"
    for p in (ours, theirs):
        p.parent.mkdir()
        p.write_text("{}")
    fb = fake(before={100}, after={100, 200, 300}, states={200: [_connected(200, theirs)], 300: [None]},
              launched=300, open_reports=100)

    with pytest.raises(bridge.BridgeError, match="No new Desktop opened Book1.pbip") as error:
        bridge.open_report(ours, timeout=0.2)
    assert fb.closed == [300]  # what this run launched; never 100 or 200, other runs' Desktops
    assert "pid 200:" in str(error.value)


def test_a_project_desktop_refuses_fails_at_once_and_its_desktop_is_closed(fake, tmp_path, monkeypatch):
    # web_traffic (2026-12-01): "Issues were found" (a circular dependency) over an Untitled
    # Desktop; the bridge only ever said "Host is not ready", and the run waited out 300s.
    ours = tmp_path / "web_traffic.pbip"
    ours.write_text("{}")
    fb = fake(before=set(), after={300}, states={300: [None]}, launched=250, open_reports=300)
    fb.shown[300] = ["Issues were found"]
    started = bridge.time.monotonic()

    captured: list[tuple[int, str, Path]] = []

    def capture(pid, title, out):
        captured.append((pid, title, out))
        return out

    monkeypatch.setattr(bridge, "capture_dialog", capture)

    with pytest.raises(bridge.ProjectRefused, match="refused web_traffic.pbip: it showed 'Issues were found'") as error:
        bridge.open_report(ours, timeout=300, evidence_dir=tmp_path / "evidence")
    assert bridge.time.monotonic() - started < 5
    assert sorted(fb.closed) == [250, 300]  # the refused Desktop too: it would never be usable
    # Its dialog was captured before it was closed: the message is only readable from the image.
    assert captured == [(300, "Issues were found", tmp_path / "evidence" / "refused-300.png")]
    assert error.value.title == "Issues were found" and error.value.image == tmp_path / "evidence" / "refused-300.png"


def test_another_dialog_is_reported_after_a_grace_period(fake, tmp_path, monkeypatch):
    """A sign-in or a prompt is this machine's trouble, not a refusal of the project."""

    ours = tmp_path / "Book1.pbip"
    ours.write_text("{}")
    fb = fake(before=set(), after={300}, states={300: [None]}, launched=300, open_reports=300)
    fb.shown[300] = ["Sign in"]
    monkeypatch.setattr(bridge, "_DIALOG_GRACE_SECONDS", 0.05)

    with pytest.raises(bridge.BridgeError, match="shown the dialog 'Sign in'") as error:
        bridge.open_report(ours, timeout=300)
    assert not isinstance(error.value, bridge.ProjectRefused)
    assert fb.closed == [300]


def test_a_dialog_while_loading_is_no_failure_when_the_project_opens(fake, tmp_path):
    ours = tmp_path / "Book1.pbip"
    ours.write_text("{}")
    fb = fake(before=set(), after={300}, states={300: [None, None, _connected(300, ours)]},
              launched=300, open_reports=300)
    fb.shown[300] = ["Loading"]

    assert bridge.open_report(ours, timeout=30) == 300
    assert fb.closed == []


def _listing() -> dict:
    # Two Desktops showing Book1: same window title, an engine each.
    return {"data": [
        {"processId": 452, "port": 53458, "parentProcessName": "PBIDesktop", "parentWindowTitle": "Book1"},
        {"processId": 39976, "port": 62505, "parentProcessName": "PBIDesktop", "parentWindowTitle": "Book1"},
    ]}


def _server(monkeypatch, children: dict[int, set[int]]) -> tuple[modeling.ModelingServer, list[dict]]:
    server = modeling.ModelingServer()
    requests: list[dict] = []

    async def call(tool: str, request: dict) -> dict:
        requests.append(request)
        return _listing() if request["operation"] == "ListLocalInstances" else {"data": "Book1-db"}

    monkeypatch.setattr(server, "call", call)
    monkeypatch.setattr(modeling, "child_processes", lambda pid: children.get(pid, set()))
    return server, requests


def test_the_model_engine_is_the_one_its_desktop_started(monkeypatch):
    server, requests = _server(monkeypatch, {42948: {39976, 7}, 36148: {452}})

    asyncio.run(server.connect_desktop(42948))

    assert requests[-1]["ConnectionString"].endswith("Data Source=localhost:62505")


def test_no_engine_of_its_own_is_an_error_not_someone_elses(monkeypatch):
    server, requests = _server(monkeypatch, {36148: {452}})

    with pytest.raises(modeling.ModelingError, match="pid 42948"):
        asyncio.run(server.connect_desktop(42948))
    assert not any(r["operation"] == "Connect" for r in requests)


def test_a_desktop_that_refuses_to_be_started_by_path_is_opened_through_its_file(fake, tmp_path, monkeypatch):
    """The Store's Desktop 2.160 (2026-12) refuses the CLI's start by file path ("spawn EPERM");
    the project is opened through its file association instead, and found as any Desktop."""

    ours = tmp_path / "a" / "Book1.pbip"
    ours.parent.mkdir()
    ours.write_text("{}")
    fb = fake(before=set(), after={300}, states={300: [_connected(300, ours)]}, launched=0, open_reports=0)
    started: list[str] = []

    def refused(*args: str, timeout: float = 120.0) -> dict:
        if args[0] == "open":
            raise bridge.BridgeError("powerbi-desktop open: UNEXPECTED_ERROR: spawn EPERM")
        return fb.run(*args, timeout=timeout)

    monkeypatch.setattr(bridge, "_run", refused)
    monkeypatch.setattr(bridge.sys, "platform", "win32")
    monkeypatch.setattr(bridge.os, "startfile", started.append, raising=False)

    assert bridge.open_report(ours, timeout=30) == 300
    assert started == [str(ours.resolve())]
