"""Crash recovery (DEVLOG 2026-12-14): a run cut off mid-step (a crash, a reboot, Ctrl+C) is
saved up to its last finished step; resumed, it closes the Desktop it left (only if it is its
own), puts the project's files back as the last finished step left them, and does the step again."""

from __future__ import annotations

import pytest

from t2pbi import cli
from t2pbi.graph import MigrationContext, migrate, nodes, resume
from t2pbi.graph.pipeline import RunStatus, saved_status
from t2pbi.graph.state import MigrationState, Recovery
from t2pbi.llm import NoAnswerChat
from t2pbi.refine.workspace import Workspace


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


def _crash_once(monkeypatch, name: str, before=None):
    """Make node ``name`` die once (after ``before(state)``, its half-done work), then work."""

    original = getattr(nodes, name)
    calls = {"n": 0}

    def node(state, runtime):  # named: LangGraph passes the runtime to a node that asks for it
        calls["n"] += 1
        if calls["n"] == 1:
            if before is not None:
                before(state)
            raise RuntimeError(f"the machine went down in {name}")
        return original(state, runtime)

    monkeypatch.setattr(nodes, name, node)
    return calls


def _refining(chat, **more) -> MigrationContext:
    return MigrationContext(chat_model=chat, refine=True, max_rounds=1, round_size=1, max_translation_attempts=1,
                            pausable=True, **more)


def test_a_run_cut_off_mid_round_is_recovered_with_the_files_put_back(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """The round dies after half-writing: a page file broken, a stray page folder. Resumed, the
    files are as round 0 left them, the round runs from its start, and is one commit."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"

    def half_done(state: MigrationState) -> None:
        pages = next(out.glob("*.Report")) / "definition" / "pages"
        next(pages.glob("*/page.json")).write_text("broken", encoding="utf-8")
        (pages / "stray").mkdir()
        (pages / "stray" / "page.json").write_text("{}", encoding="utf-8")

    calls = _crash_once(monkeypatch, "fix_round", half_done)
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"]])
    context = _refining(chat)

    with pytest.raises(RuntimeError, match="went down in fix_round"):
        migrate(book1_sheets_twb, out, context)
    assert saved_status(out) is RunStatus.INTERRUPTED

    done = resume(out, context, {"action": "continue"})

    assert calls["n"] == 2 and len(chat.briefs) == 1  # the round, done once, from its start
    pages = next(out.glob("*.Report")) / "definition" / "pages"
    assert not (pages / "stray").exists()
    assert all(p.read_text(encoding="utf-8") != "broken" for p in pages.glob("*/page.json"))
    assert done.pbip_path is not None and saved_status(out) is RunStatus.FINISHED
    note = next(i.message for i in done.report.issues if i.stage == "recover")
    assert note.startswith("Recovered a run cut off in fix_round: the files put back") and "goes on with fix_round" in note
    workspace = Workspace(done.pbip_path)
    assert workspace.committed(pages / "stray" / "page.json") is None  # the half-done work never reached the history
    assert workspace.diff() == ""


def test_a_run_cut_off_in_its_assessment_reopens_desktop_and_closes_the_one_it_left(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    _no_validators(monkeypatch)
    out = tmp_path / "out"
    original, seen = nodes.assess, {"n": 0}

    def assess(state, runtime):
        seen["n"] += 1
        if seen["n"] == 2:  # round 1's assessment
            raise RuntimeError("the machine went down in assess")
        return original(state, runtime)

    monkeypatch.setattr(nodes, "assess", assess)
    context = _refining(scripted_agent_chat(scripts=[["NO CHANGE: round 1"]]))
    with pytest.raises(RuntimeError):
        migrate(book1_sheets_twb, out, context)
    left = fake_desktop.opened[-1]  # still running: the process died, not Desktop
    assert left not in fake_desktop.closed

    done = resume(out, context, {"action": "continue"})

    assert left in fake_desktop.closed and fake_desktop.opened[-1] != left  # closed, and a new one opened
    note = next(i.message for i in done.report.issues if i.stage == "recover")
    assert "its Desktop closed" in note and "goes on with sync_desktop" in note


def test_a_desktop_that_isnt_the_runs_own_is_never_closed(tmp_path, fake_desktop):
    """After a reboot the saved process id may be another program's: only a Desktop showing this
    run's project is closed."""

    state = MigrationState(input_path="x", out_dir=str(tmp_path), pbip_path=str(tmp_path / "B.pbip"),
                           desktop_pid=4242, desktop_status="open", recover=Recovery(interrupted="assess"))

    update = nodes.recover(state)

    assert fake_desktop.closed == [] and update["desktop_pid"] is None
    assert update["recover"].resume_to == "sync_desktop" and not update["recover"].closed_desktop


def test_a_run_cut_off_in_the_first_pass_translates_again(superstore_twb, tmp_path, monkeypatch):
    out = tmp_path / "out"
    _crash_once(monkeypatch, "translate_expressions")
    context = MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False, pausable=True)

    with pytest.raises(RuntimeError):
        migrate(superstore_twb, out, context)
    with pytest.raises(ValueError, match="cut off mid-step, not paused"):
        resume(out, context, {"action": "finish"})
    done = resume(out, context, {"action": "continue"})

    assert done.pbip_path is not None and saved_status(out) is RunStatus.FINISHED
    again = resume(out, context, {"action": "continue"})  # finished: returned as it ended
    assert again.pbip_path == done.pbip_path


def test_ctrl_c_stops_the_cli_with_the_way_to_resume(monkeypatch, capsys, superstore_twb, tmp_path):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.setattr(cli, "missing_validators", list)
    monkeypatch.setattr(cli, "missing_desktop", list)
    monkeypatch.setattr(cli, "build_chat_model", NoAnswerChat)

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "migrate", interrupted)
    out = tmp_path / "out"

    assert cli.main(["migrate", str(superstore_twb), "--out", str(out), "--quiet"]) == cli.INTERRUPTED
    assert f't2pbi resume "{out.resolve()}"' in capsys.readouterr().err
