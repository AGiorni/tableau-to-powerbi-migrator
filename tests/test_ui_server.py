"""The supervisor UI's server and controls (t2pbi.ui.server, t2pbi.ui.launch; 2026-12-15): it
reads runs, starts and controls them as ``t2pbi`` processes (never running the graph itself), and
refuses what a web page elsewhere could ask of it. No process is started here: spawning is faked."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from t2pbi import control
from t2pbi.graph import MigrationContext, migrate, nodes
from t2pbi.ui import launch
from t2pbi.ui.runs import run_key
from t2pbi.ui.server import create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
OURS = {"x-t2pbi": "1", "origin": BASE}


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


@pytest.fixture
def root(tmp_path):
    (tmp_path / "runs").mkdir()
    return tmp_path / "runs"


@pytest.fixture
def client(root):
    return TestClient(create_app(root, port=PORT, dist=None), base_url=BASE)


@pytest.fixture
def spawned(monkeypatch):
    calls: list[tuple] = []

    def spawn(folder, args, what):
        calls.append((folder, args, what))
        return 4242

    monkeypatch.setattr(launch, "_spawn", spawn)
    return calls


@pytest.fixture
def refined(root, book1_sheets_twb, monkeypatch, scripted_agent_chat, fake_desktop):
    """A finished refining run, saved as the CLI saves one."""

    _no_validators(monkeypatch)
    out = root / "Book1" / "done"
    (out / control.RUN_DIR).mkdir(parents=True)
    (out / control.RUN_DIR / "run.json").write_text(json.dumps({"input": str(book1_sheets_twb), "refine": True}),
                                                    encoding="utf-8")
    context = MigrationContext(chat_model=scripted_agent_chat(scripts=[["NO CHANGE: round 1"]]), refine=True,
                               max_rounds=1, round_size=1, max_translation_attempts=1, pausable=True)
    assert migrate(book1_sheets_twb, out, context).paused is None
    return out


def _beat(out, **more) -> None:
    now = datetime.now(UTC).isoformat()
    control.write_json(out / control.RUN_DIR / control.PROCESS, {"pid": 4242, "command": "migrate", "beat": now, **more})


def test_it_lists_and_shows_runs(client, refined):
    [summary] = client.get("/api/runs").json()
    assert summary["id"] == "Book1/done" and summary["status"] == "finished"

    view = client.get(f"/api/runs/{summary['key']}").json()
    assert view["summary"]["key"] == summary["key"] and view["rounds"][0]["round"] == 1
    stat = client.get(f"/api/runs/{summary['key']}/rounds/1/diff").text
    assert stat.startswith("commit ")
    assert client.get(f"/api/runs/{run_key('../elsewhere')}").status_code == 404


def test_it_serves_a_runs_pictures_and_nothing_else(client, refined):
    key = run_key("Book1/done")
    assert client.get(f"/api/runs/{key}/capture/no-such-page/0").status_code == 404
    assert client.get(f"/api/runs/{key}/reference/0", params={"page": "../../.env"}).status_code == 404
    assert client.get(f"/api/runs/{key}/capture/..%2F..%2F.env/0").status_code == 404


def test_it_answers_only_its_own_address_and_its_own_page(client, root, spawned):
    assert client.get("/api/runs", headers={"host": "evil.example"}).status_code == 403  # DNS rebinding
    body = {"workbook": "x.twb"}
    assert client.post("/api/runs", json=body).status_code == 403  # no header: not from the UI
    refused = client.post("/api/runs", json=body, headers={"x-t2pbi": "1", "origin": "https://evil.example"})
    assert refused.status_code == 403
    assert spawned == []


def test_start_builds_the_cli_command(client, root, spawned, book1_sheets_twb, tmp_path):
    shots = tmp_path / "shots"
    shots.mkdir()
    answer = client.post("/api/runs", headers=OURS, json={
        "workbook": str(book1_sheets_twb), "screenshots": str(shots), "budget": 2.5, "rounds": 3,
        "packaged_data": True})

    assert answer.status_code == 200
    [(folder, args, what)] = spawned
    assert what == "migrate" and folder.parent == root / book1_sheets_twb.stem
    assert args == ["migrate", str(book1_sheets_twb), "--out", str(folder), "--refine", "--reference-images", str(shots),
                    "--budget", "2.5", "--rounds", "3", "--use-packaged-data"]
    assert client.post("/api/runs", headers=OURS, json={"workbook": str(tmp_path / "no.twb")}).status_code == 409


def test_pause_stop_and_resume(client, root, spawned, monkeypatch):
    out = root / "w" / "going"
    (out / control.RUN_DIR).mkdir(parents=True)
    (out / control.RUN_DIR / "run.json").write_text("{}", encoding="utf-8")
    key = run_key("w/going")
    assert client.post(f"/api/runs/{key}/pause", headers=OURS).status_code == 409  # not going

    _beat(out)
    assert client.post(f"/api/runs/{key}/pause", headers=OURS).status_code == 200 and control.pause_requested(out)
    assert client.post(f"/api/runs/{key}/cancel-pause", headers=OURS).status_code == 200
    assert not control.pause_requested(out)
    assert client.post(f"/api/runs/{key}/resume", headers=OURS, json={}).status_code == 409  # still going

    stopping = []
    monkeypatch.setattr(launch.threading, "Thread",
                        lambda target, args, **_: type("T", (), {"start": lambda self: stopping.append(args)})())
    assert client.post(f"/api/runs/{key}/stop", headers=OURS).status_code == 200
    assert (out / control.RUN_DIR / control.STOP_REQUEST).exists() and stopping

    _beat(out, ended="now", exit_code=130)
    assert client.post(f"/api/runs/{key}/resume", headers=OURS, json={"add_budget": 2}).status_code == 200
    assert client.post(f"/api/runs/{key}/resume", headers=OURS, json={"finish": True}).status_code == 200
    assert [args for _, args, _ in spawned] == [["resume", str(out), "--add-budget", "2"], ["resume", str(out), "--finish"]]


def test_a_stop_that_isnt_heeded_kills_the_process_and_closes_its_desktop(refined, monkeypatch, fake_desktop):
    killed = []
    monkeypatch.setattr(launch, "_kill", killed.append)
    pbip = next(refined.glob("*.pbip"))
    pid = fake_desktop.open_report(pbip)  # a Desktop the cut-off run left, showing its project
    _beat(refined)

    assert launch.finish_stop(refined, {"pid": 4242}, wait=0.05, poll=0.01)
    assert killed == [4242] and pid in fake_desktop.closed


def test_open_a_copy_of_the_latest_round_never_the_working_folder(refined):
    opened = []
    copy = launch.open_copy(refined, opener=opened.append)

    assert opened == [copy] and copy.is_file() and copy.suffix == ".pbip"
    assert copy.parent.parent == refined / control.RUN_DIR / launch.VIEWS
    head = subprocess.run(["git", "-C", str(refined), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert copy.parent.name == f"commit-{head}"
    assert (copy.parent / f"{copy.stem}.Report").is_dir() and not (copy.parent / ".git").exists()


def test_it_shows_the_handover_and_opens_what_a_finished_run_made(client, refined, monkeypatch):
    opened, shown = [], []
    monkeypatch.setattr(launch, "_open", opened.append)
    monkeypatch.setattr(launch, "_reveal", shown.append)
    key = run_key("Book1/done")
    pbip = next(refined.glob("*.pbip"))

    page = client.get(f"/api/runs/{key}/handover").json()
    assert page["path"] == str(refined / "handover.md") and "<h2>1. Summary</h2>" in page["html"]

    for what, path in (("project", pbip), ("handover", refined / "handover.md"), ("problems", refined / "problems.csv")):
        answer = client.post(f"/api/runs/{key}/open", headers=OURS, json={"what": what})
        assert answer.status_code == 200 and answer.json()["path"] == str(path)
    assert opened == [pbip, refined / "handover.md", refined / "problems.csv"]  # the project itself: the run is over
    assert client.post(f"/api/runs/{key}/open", headers=OURS, json={"what": "folder"}).status_code == 200
    assert shown == [pbip]

    assert client.post(f"/api/runs/{key}/open", headers=OURS, json={"what": "C:/Windows/notepad.exe"}).status_code == 422
    assert client.post(f"/api/runs/{key}/open", json={"what": "project"}).status_code == 403  # not from the UI
    assert len(opened) == 1 + 2


def test_a_run_that_can_go_on_never_opens_its_working_folder(client, root, monkeypatch):
    opened = []
    monkeypatch.setattr(launch, "_open", opened.append)
    out = root / "w" / "going"
    (out / control.RUN_DIR).mkdir(parents=True)
    (out / "w.pbip").write_text("{}", encoding="utf-8")
    _beat(out)
    key = run_key("w/going")

    refused = client.post(f"/api/runs/{key}/open", headers=OURS, json={"what": "project"})
    assert refused.status_code == 409 and "open a copy" in refused.json()["detail"]
    assert client.get(f"/api/runs/{key}/handover").status_code == 404  # written when the run ends
    assert client.post(f"/api/runs/{key}/open", headers=OURS, json={"what": "handover"}).status_code == 409
    assert opened == []


def test_more_rounds_for_a_finished_run_not_while_desktop_shows_it(client, refined, spawned, fake_desktop):
    key = run_key("Book1/done")
    assert client.get(f"/api/runs/{key}").json()["summary"]["can_extend"]
    asked = f"/api/runs/{key}/more-rounds"

    assert client.post(asked, json={"rounds": 2}).status_code == 403  # not from the UI
    assert client.post(asked, headers=OURS, json={"rounds": 0}).status_code == 422
    assert client.post(asked, headers=OURS, json={"rounds": 21}).status_code == 422
    pid = fake_desktop.open_report(next(refined.glob("*.pbip")))  # the user's own, perhaps with unsaved changes
    refused = client.post(asked, headers=OURS, json={"rounds": 2})
    assert refused.status_code == 409 and "Close it first" in refused.json()["detail"]
    fake_desktop.close(pid)

    assert client.post(asked, headers=OURS, json={"rounds": 2, "problems": ["x"] * 201}).status_code == 422
    unknown = client.post(asked, headers=OURS, json={"rounds": 2, "problems": ["Nowhere::judge: page layout"]})
    assert unknown.status_code == 409 and unknown.json()["detail"] == (
        "No problem 'Nowhere::judge: page layout' is on the run's list.")

    assert client.post(asked, headers=OURS, json={"rounds": 2, "add_budget": 1.5}).status_code == 200
    pick = client.get(f"/api/runs/{key}").json()["result"]["more"]["candidates"][0]
    assert client.post(asked, headers=OURS, json={"rounds": 1, "problems": [pick, pick]}).status_code == 200
    assert spawned == [(refined, ["resume", str(refined), "--more-rounds", "2", "--add-budget", "1.5"], "resume"),
                       (refined, ["resume", str(refined), "--more-rounds", "1", f"--problem={pick}"], "resume")]


def test_more_rounds_only_for_a_run_that_finished(client, root, spawned):
    out = root / "w" / "going"
    (out / control.RUN_DIR).mkdir(parents=True)
    (out / control.RUN_DIR / "run.json").write_text("{}", encoding="utf-8")
    key = run_key("w/going")
    _beat(out)

    going = client.post(f"/api/runs/{key}/more-rounds", headers=OURS, json={"rounds": 2})
    assert going.status_code == 409 and going.json()["detail"] == "The run is still going."
    _beat(out, ended="now", exit_code=130)
    cut_off = client.post(f"/api/runs/{key}/more-rounds", headers=OURS, json={"rounds": 2})
    assert cut_off.status_code == 409 and "Only a run that finished" in cut_off.json()["detail"]
    assert spawned == []


def test_the_stream_sends_the_run(client, refined):
    key = run_key("Book1/done")
    with client.stream("GET", f"/api/runs/{key}/stream") as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                assert json.loads(line.removeprefix("data: "))["summary"]["status"] == "finished"
                break


def test_the_form_checks_a_workbook_and_its_screenshots(client, book1_sheets_twb, tmp_path):
    shots = tmp_path / "shots"
    (shots / "Sales by Category").mkdir(parents=True)  # a sheet's name, normalised as the run does
    (shots / "Sales by Category" / "1.png").write_bytes(b"png")
    (shots / "nothing like it").mkdir()

    answer = client.get("/api/check", params={"workbook": str(book1_sheets_twb), "screenshots": str(shots)}).json()

    assert answer["pages"] and answer["screenshots_folder"] and answer["unmatched"] == ["nothing like it"]
    assert client.get("/api/check", params={"workbook": str(tmp_path / "x.txt")}).status_code == 400
    listing = client.get("/api/browse", params={"path": str(book1_sheets_twb.parent)}).json()
    assert {"name": book1_sheets_twb.name, "path": str(book1_sheets_twb), "kind": "workbook"} in listing["entries"]


def test_the_form_lists_the_pages_the_run_makes(client, book1_twb):
    """Book1's sheets are all visible, but four are visuals on its dashboard, not pages: their
    screenshots are said to be unjudged, not misnamed. The one in a tooltip is a tooltip page."""

    shots = book1_twb.parent / "screenshots"
    answer = client.get("/api/check", params={"workbook": str(book1_twb), "screenshots": str(shots)}).json()

    assert [(p["name"], p["kind"], p["screenshots"]) for p in answer["pages"]] == [
        ("Tooltip: Profit Ratio by City", "tooltip", 1), ("Executive Overview", "dashboard", 1)]
    assert sorted(answer["not_judged"]) == [
        "Key Performance Indicators", "Sales by Category", "Sales by segment", "profit ratio by geography"]
    assert answer["unmatched"] == [] and answer["packaged"] is False
