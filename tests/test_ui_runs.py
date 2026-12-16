"""The supervisor UI's reading of run folders (t2pbi.ui.runs; the owner's decisions, 2026-12-15):
each status, the stage track, the problems, rounds, spending and pages, and the signals that the
agents are struggling. The run folders are made by real offline runs (scripted agents, a fake
Desktop), as the CLI would make them."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from t2pbi import control
from t2pbi.config import Prices
from t2pbi.graph import MigrationContext, migrate, nodes
from t2pbi.graph.state import MigrationState
from t2pbi.observe.budget import BudgetMeter
from t2pbi.observe.recorder import RunRecorder
from t2pbi.refine import pictures
from t2pbi.refine.problems import RoundOutcome, rank, retryable
from t2pbi.ui import runs, words
from t2pbi.ui.runs import RunReader

PRICES = Prices(input=10.0, cached_input=1.0, output=10.0)
DOLLAR = {"input_tokens": 100_000, "output_tokens": 0, "total_tokens": 100_000}


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


def _run(workbook, out, chat, *, budget=None, rounds=2, settings=True):
    """A refining run in ``out`` as the CLI makes one: its settings, spending and event log."""

    folder = out / control.RUN_DIR
    folder.mkdir(parents=True, exist_ok=True)
    if settings:
        (folder / "run.json").write_text(json.dumps({"input": str(workbook), "out": str(out), "refine": True,
                                                     "rounds": rounds, "budget": budget}), encoding="utf-8")
    meter = BudgetMeter(PRICES, budget=budget, path=folder / "spend.json")
    with RunRecorder(events=folder / "events.jsonl") as recorder:
        context = MigrationContext(chat_model=chat, refine=True, max_rounds=rounds, round_size=1,
                                   max_translation_attempts=1, pausable=True, budget_meter=meter,
                                   callbacks=(recorder,))
        return migrate(workbook, out, context)


@pytest.fixture
def finished(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop):
    _no_validators(monkeypatch)
    out = tmp_path / "runs" / "Book1" / "2026-12-15_0900"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]], usage=DOLLAR)
    done = _run(book1_sheets_twb, out, chat)
    assert done.paused is None
    return out


def test_a_finished_run(finished):
    reader = RunReader(finished.parents[1])
    [summary] = reader.summaries()

    assert (summary.id, summary.name, summary.status, summary.status_text) == (
        "Book1/2026-12-15_0900", "Book1", "finished", "Finished")
    assert summary.refine and summary.rounds == 2 and summary.spent == 2.0
    assert not summary.can_resume  # finished: nothing to resume
    assert runs.run_folder(reader.root, summary.key) == finished.resolve()

    view = reader.view(finished)
    assert [s.label for s in view.stages][:6] == ["Read workbook", "Model", "Calculations", "Visuals",
                                                  "Write and validate", "Desktop"]
    assert all(s.state == "done" for s in view.stages)
    assert view.stages[-1].label == "Handover" and any(s.seconds > 0 for s in view.stages)
    assert view.now is None and view.pause is None
    agent = view.spending.rows[0]  # the most spent first; the translator's calls too
    assert (agent.label, agent.calls, agent.cost) == ("Agent rounds", 2, 2.0)
    assert [r.round for r in view.rounds] == [1, 2] and view.rounds[0].said is not None
    assert len(view.problems) == sum(summary.problems.model_dump().values())
    assert view.activity and view.activity[0].text == "Session 1 ended"  # newest first
    assert any(a.text == "Agent fixing problems" and "fix_round" in a.detail for a in view.activity)


def test_a_finished_run_says_what_it_made_and_where(finished):
    """The hand-off: the project, the handover, the ledger and the history, each with its full
    path; where to start; and the handover itself as a page."""

    reader = RunReader(finished.parents[1])
    view = reader.view(finished)

    assert view.summary.detail == "Done: the project and its handover are ready"
    result = view.result
    assert result.headline == "The Power BI project is ready"
    assert [d.kind for d in result.deliverables] == ["project", "handover", "problems", "history"]  # no data: not packaged
    paths = {d.kind: d.path for d in result.deliverables}
    assert paths["project"] == view.pbip and paths["project"].endswith(".pbip")
    assert paths["handover"] == str(finished / "handover.md") and paths["problems"] == str(finished / "problems.csv")
    assert paths["history"] == str(finished)
    counts = view.summary.problems
    found = counts.open + counts.resolved + counts.set_aside
    assert result.counts.startswith(f"{counts.resolved} of {found} problem")
    assert result.start_here.startswith("Read the handover")

    page = reader.handover(finished)
    assert page.path == paths["handover"]
    assert "<h1>Handover: " in page.html and "<h2>1. Summary</h2>" in page.html


def test_a_finished_run_with_work_left_offers_more_rounds(finished):
    """What more rounds would work on (the open problems first, then the ones set aside) and what
    a round has cost so far, for the box that asks for them."""

    reader = RunReader(finished.parents[1])
    view = reader.view(finished)
    _, state = reader.saved(finished)

    assert view.summary.can_extend
    more = view.result.more
    assert (more.open, more.set_aside) == (len(rank(state.problems)), len(retryable(state.problems)))
    assert more.open + more.set_aside > 0 and more.plan.startswith(("Works on the", "No problem is open"))
    # What can be picked instead: the open ones in the rounds' order, then the ones set aside.
    assert more.candidates == [p.key for p in [*rank(state.problems), *retryable(state.problems)]]
    assert more.picked_plan == words.MORE_ROUNDS_PICKED
    assert (more.per_round, more.cost) == (1.0, "A round has cost about 1.00 USD so far.")  # 2.00 over 2 rounds
    assert not more.budgeted  # no budget: nothing to add before the rounds


def test_more_rounds_say_what_they_work_on_first():
    assert words.more_rounds_plan(5, 7) == ("Works on the 5 problems still open first; when none is left, retries the 7 "
                                            "set aside.")
    assert words.more_rounds_plan(1, 0) == "Works on the 1 problem still open."
    assert words.more_rounds_plan(0, 3) == "No problem is open: retries the 3 problems set aside."


def test_the_handover_page_shows_markup_in_the_brief_as_text():
    """The brief holds what the LLM wrote and names from someone else's workbook: no HTML of theirs
    reaches the page, and no script link."""

    html = runs.render_markdown("| What | Said |\n|---|---|\n| <img src=x onerror=alert(1)> | [x](javascript:alert(1)) |")

    assert "<table>" in html and "<td>&lt;img src=x onerror=alert(1)&gt;</td>" in html
    assert "<img" not in html and 'href="javascript' not in html


def test_a_run_paused_at_the_users_request(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop):
    _no_validators(monkeypatch)
    out = tmp_path / "runs" / "Book1" / "paused"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"]])
    original = nodes.fix_round

    def fix_round(state, runtime):  # the user presses "Pause" while round 1 runs
        control.request_pause(out)
        return original(state, runtime)

    monkeypatch.setattr(nodes, "fix_round", fix_round)
    assert _run(book1_sheets_twb, out, chat, rounds=3).paused is not None

    reader = RunReader(tmp_path / "runs")
    view = reader.view(out)

    assert (view.summary.status, view.summary.detail, view.summary.can_resume) == (
        "paused", "Paused at your request", True)
    assert view.pause.reason == "asked" and view.pause.next == "the next round"
    assert (view.pause.reason_text, view.pause.detail) == ("Paused at your request", "")  # said once
    assert view.pause.finish == "end on the latest round that opens and validates"
    states = {s.label: s.state for s in view.stages}
    assert states["Round 1"] == "done" and states["Round 2"] == "paused" and states["Round 3"] == "todo"
    assert view.result is None and reader.handover(out) is None  # nothing handed over yet
    assert not view.summary.can_extend  # it still has its own rounds
    first = json.loads((out / control.RUN_DIR / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    _beat(out, started="2099-01-01T00:00:00+00:00", ended="now", exit_code=3)  # a later session's process.json
    assert reader.summary(out).started == first["at"]  # when the run first started, not its latest session


def test_a_run_cut_off_mid_step(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop):
    _no_validators(monkeypatch)
    out = tmp_path / "runs" / "cut"
    original = nodes.assess
    calls = {"n": 0}

    def assess(state, runtime):
        calls["n"] += 1
        if calls["n"] == 2:  # round 1's assessment
            raise RuntimeError("the machine went down")
        return original(state, runtime)

    monkeypatch.setattr(nodes, "assess", assess)
    with pytest.raises(RuntimeError):
        _run(book1_sheets_twb, out, scripted_agent_chat(scripts=[["NO CHANGE: round 1"]]))

    summary = RunReader(tmp_path / "runs").summary(out)
    assert summary.status == "interrupted" and summary.can_resume
    assert summary.detail == "Stopped during: measuring the report. Resume to redo that step."


def _beat(out, **more) -> None:
    now = datetime.now(UTC).isoformat()
    control.write_json(out / control.RUN_DIR / control.PROCESS,
                       {"pid": 1, "command": "migrate", "started": now, "beat": now, **more})


def test_a_running_run_says_what_it_is_doing_and_how_far_the_round_is(tmp_path):
    out = tmp_path / "runs" / "going"
    events = out / control.RUN_DIR / "events.jsonl"
    events.parent.mkdir(parents=True)
    lines = [{"kind": "session", "state": "start", "session": 1, "at": "t"},
             {"kind": "step", "state": "start", "step": "ingest", "phase": "first pass", "session": 1, "at": "t"},
             {"kind": "step", "state": "end", "step": "ingest", "phase": "first pass", "seconds": 2, "session": 1, "at": "t"},
             {"kind": "step", "state": "start", "step": "fix_round", "phase": "round 1", "session": 1, "at": "t0"}]
    lines += [{"kind": "call", "step": "fix_round", "phase": "round 1", "session": 1, "at": "t", "seconds": 1,
               "usage": {"input": 10, "output": 5}}] * 3
    events.write_text("".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8")
    _beat(out)
    control.request_pause(out)

    view = RunReader(tmp_path / "runs").view(out)

    assert view.summary.status == "running" and view.summary.pause_requested
    assert view.summary.detail == "Agent fixing problems · pausing at the next stop point"
    assert (view.now.text, view.now.calls, view.now.since) == ("Round 1 · agent fixing problems", 3, "t0")
    assert view.now.max_calls == MigrationContext.max_round_steps
    assert {s.key: s.state for s in view.stages}["read"] == "done"


def test_a_run_that_couldnt_start_says_why(tmp_path):
    out = tmp_path / "runs" / "failed"
    _beat(out, ended="now", exit_code=2)
    (out / control.RUN_DIR / "console.log").write_text(
        "=== t2pbi migrate\nt2pbi needs its validators; install the TMDL validator.\n", encoding="utf-8")

    view = RunReader(tmp_path / "runs").view(out)

    assert view.summary.status == "failed" and view.summary.status_text == "Couldn't start"
    assert view.summary.detail == "t2pbi needs its validators; install the TMDL validator."
    assert "TMDL validator" in view.console


def test_a_run_from_run_example_reads_its_settings_one_folder_up(tmp_path):
    out = tmp_path / "runs" / "hr_attrition" / "2026-12-09_1231_113a62" / "project"
    (out / control.RUN_DIR).mkdir(parents=True)
    (out.parent / "example.json").write_text(json.dumps({"example": "hr_attrition", "workbook": "w.twbx",
                                                         "started": "2026-12-09T12:31:00+10:00"}), encoding="utf-8")
    [summary] = RunReader(tmp_path / "runs").summaries()
    assert (summary.name, summary.started, summary.can_resume) == ("hr_attrition", "2026-12-09T12:31:00+10:00", False)
    assert "scripts/run_example.py" in summary.resume_hint


def test_a_key_never_leads_outside_the_runs(tmp_path):
    (tmp_path / "secret" / control.RUN_DIR).mkdir(parents=True)
    (tmp_path / "runs").mkdir()
    for rid in ("../secret", "..", "C:/Windows", "nothing"):
        with pytest.raises(KeyError):
            runs.run_folder(tmp_path / "runs", runs.run_key(rid))
    with pytest.raises(KeyError):
        runs.run_folder(tmp_path / "runs", "not base64 !")


def test_signals_say_where_the_agents_struggle():
    state = MigrationState(input_path="x", out_dir="y", rounds=[
        RoundOutcome(round=0), RoundOutcome(round=1, targets=["p::a"], resolved=[]),
        RoundOutcome(round=2, targets=["p::b"], resolved=["p::b"])])
    problems = [
        {"key": "p::a", "page": "Overview", "element": "sheet 'Sales'", "status": "open", "attempts": 2,
         "description": "wrong totals", "came_back_in_rounds": []},
        {"key": "p::c", "page": "Overview", "element": "visual 'Map'", "status": "open", "attempts": 0,
         "description": "no legend", "came_back_in_rounds": [2, 4]},
        {"key": "p::d", "page": "Detail", "element": "", "status": "open", "attempts": 1,
         "description": "clipped", "came_back_in_rounds": [3]},
        # Came back, but no longer open: no banner, the problem list's filters have them.
        {"key": "p::b", "page": "Overview", "element": "", "status": "set aside", "attempts": 1,
         "why_not_resolved": "set aside: the agent can't change its cause", "came_back_in_rounds": [2]},
        {"key": "p::e", "page": "Overview", "element": "sheet 'KPIs'", "status": "resolved", "attempts": 1,
         "description": "captions", "came_back_in_rounds": [3]},
    ]
    calls = [{"kind": "call", "step": "fix_round", "phase": "round 1", "session": 1}] * MigrationContext.max_round_steps
    failures = [{"kind": "failure", "failure": "retried attempt"}] * 2 + [{"kind": "failure", "failure": "failed call"}]

    signals = runs._signals(problems, state, calls + failures)

    # One banner per kind, naming the open problems it is about.
    assert [(s.kind, s.title, s.keys) for s in signals] == [
        ("tried", "1 open problem tried twice or more", ["p::a"]),
        ("came_back", "2 open problems came back after being resolved", ["p::c", "p::d"]),
        ("no_progress", "Round 1 resolved nothing", []),
        ("call_budget", "Round 1 used its whole call budget", []),
        ("llm", "LLM trouble", []),
    ]
    assert signals[0].detail == "Overview · sheet 'Sales'"
    assert signals[1].detail == "Overview · visual 'Map'; Detail"
    assert [s.label for s in signals[:2]] == ["Tried twice or more, still open", "Came back, still open"]
    assert signals[-1].detail == "2 retried attempts, 1 failed call"


def test_no_banner_once_the_problems_it_named_are_resolved():
    state = MigrationState(input_path="x", out_dir="y", rounds=[RoundOutcome(round=0)])
    problems = [{"key": "p::a", "page": "Overview", "element": "", "status": "resolved", "attempts": 2,
                 "description": "x", "came_back_in_rounds": [2, 3]}]

    assert runs._signals(problems, state, []) == []


def test_a_page_capture_per_round_and_the_latest_for_older_runs(tmp_path):
    work = pictures.work_dir(tmp_path)
    for n in (0, 1):
        record = pictures.judgement_path(work, n, "p1")
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("{}", encoding="utf-8")
    latest = pictures.shot_path(work, "p1")
    latest.parent.mkdir(parents=True)
    latest.write_bytes(b"png")

    assert runs.capture_path(tmp_path, "p1", 1) == latest  # an older run: the latest only
    assert runs.capture_path(tmp_path, "p1", 0) is None
    kept = pictures.round_shot_path(work, 0, "p1")
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"png")
    assert runs.capture_path(tmp_path, "p1", 0) == kept
