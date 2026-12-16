"""The CLI's own checks: what it refuses before a migration starts."""

from __future__ import annotations

import pytest

from t2pbi import cli


@pytest.fixture(autouse=True)
def _no_env_file(monkeypatch, tmp_path):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "no.env"))


def _nothing_written(out) -> None:
    """Nothing but the run's process record (t2pbi.control), which says it couldn't start: the
    supervisor UI shows that."""

    import json

    written = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert written == [".t2pbi/process.json"]
    record = json.loads((out / ".t2pbi" / "process.json").read_text(encoding="utf-8"))
    assert record["exit_code"] == 2 and record["ended"]


def test_a_run_without_the_validators_is_refused(monkeypatch, capsys, superstore_twb, tmp_path):
    monkeypatch.setattr(cli, "missing_validators", lambda: ["the TMDL validator: build it"])
    monkeypatch.setattr(cli, "build_chat_model", lambda: pytest.fail("the LLM is asked for after the validators"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path)]) == 2
    assert "t2pbi needs its validators; install the TMDL validator: build it." in capsys.readouterr().err
    _nothing_written(tmp_path)


def test_a_run_without_desktops_tools_is_refused(monkeypatch, capsys, superstore_twb, tmp_path):
    """Every run opens the project in Power BI Desktop, so its tools are required up front."""

    monkeypatch.setattr(cli, "missing_validators", list)
    monkeypatch.setattr(cli, "missing_desktop", lambda: ["the Desktop Bridge CLI (powerbi-desktop): npm ci in tools/"])
    monkeypatch.setattr(cli, "build_chat_model", lambda: pytest.fail("the LLM is asked for after Desktop"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path)]) == 2
    assert ("t2pbi opens every project in Power BI Desktop; it needs the Desktop Bridge CLI (powerbi-desktop): "
            "npm ci in tools/.") in capsys.readouterr().err
    _nothing_written(tmp_path)


def _tools_present(monkeypatch):
    monkeypatch.setattr(cli, "missing_validators", list)
    monkeypatch.setattr(cli, "missing_desktop", list)


def test_a_run_whose_llm_doesnt_answer_a_test_call_is_refused(monkeypatch, capsys, superstore_twb, tmp_path,
                                                              unavailable_chat):
    _tools_present(monkeypatch)
    monkeypatch.setattr(cli, "build_chat_model", unavailable_chat)
    monkeypatch.setattr(cli, "migrate", lambda *_args: pytest.fail("a migration started with an LLM that doesn't answer"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path / "out")]) == 2
    assert ("t2pbi needs an LLM, and Azure OpenAI didn't answer a test call: ModelTimeoutError: Request timed out. "
            "Check T2PBI_AZURE_OPENAI_*") in capsys.readouterr().err
    _nothing_written(tmp_path / "out")


def test_a_run_whose_llm_stops_answering_pauses_resumably(monkeypatch, capsys, book1_sheets_twb, tmp_path,
                                                         unavailable_chat):
    """It answers the test call, then nothing: the run pauses in the translator (the owner's
    decision, 2026-12-14; it stopped before), saved with its settings, exit 3, the reason and how
    to resume on stderr. No project yet."""

    import json

    _tools_present(monkeypatch)
    monkeypatch.setattr(cli, "build_chat_model", lambda: unavailable_chat(answers=1))
    out_dir = tmp_path / "out"

    assert cli.main(["migrate", str(book1_sheets_twb), "--out", str(out_dir), "--quiet"]) == cli.PAUSED
    out, err = capsys.readouterr()
    assert "t2pbi paused: The LLM stopped answering: 2 model call(s) in a row got no answer" in err
    assert f't2pbi resume "{out_dir.resolve()}" --finish' in err and "Next: translate_expressions." in err
    assert "Wrote project" not in out and not list(tmp_path.rglob("*.pbip"))
    settings = json.loads((out_dir / ".t2pbi" / "run.json").read_text(encoding="utf-8"))
    assert settings["input"] == str(book1_sheets_twb.resolve()) and settings["budget"] is None
    assert (out_dir / ".t2pbi" / "checkpoints.sqlite").is_file()
    # What the supervisor UI reads: the process record, and the live event log of the run.
    assert json.loads((out_dir / ".t2pbi" / "process.json").read_text(encoding="utf-8"))["exit_code"] == cli.PAUSED
    events = [json.loads(line) for line in (out_dir / ".t2pbi" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[0]["kind"] == "session" and any(e.get("step") == "translate_expressions" for e in events)
    assert any(e.get("step") == "pause" and e.get("state") == "paused" for e in events)


def test_resume_needs_a_paused_run(capsys, tmp_path):
    assert cli.main(["resume", str(tmp_path)]) == 2
    assert "No run to resume in" in capsys.readouterr().err


def test_a_budget_needs_prices(monkeypatch, capsys, superstore_twb, tmp_path):
    _tools_present(monkeypatch)
    for name in ("T2PBI_PRICE_INPUT", "T2PBI_PRICE_CACHED_INPUT", "T2PBI_PRICE_OUTPUT"):
        monkeypatch.delenv(name, raising=False)  # another test may have loaded the developer's .env
    monkeypatch.setattr(cli, "build_chat_model", lambda: pytest.fail("the LLM is asked for after the budget's prices"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path / "out"), "--budget", "5"]) == 2
    assert "A budget needs the model's prices" in capsys.readouterr().err


def test_the_eula_is_asked_of_the_user_never_accepted(monkeypatch):
    from t2pbi import desktop
    from t2pbi.desktop import bridge, modeling

    monkeypatch.setattr(desktop.sys, "platform", "win32")
    monkeypatch.setattr(bridge, "available", lambda: True)
    monkeypatch.setattr(desktop, "find_node_tool", lambda _name: "found")
    monkeypatch.delenv(modeling.EULA_VARIABLE, raising=False)

    missing = desktop.missing_desktop()

    assert len(missing) == 1 and "PBI_MODELING_MCP_ACCEPT_EULA=true" in missing[0]
    assert not modeling.eula_accepted()  # checking for it never sets it


@pytest.mark.parametrize("flag", ["--no-validate", "--no-desktop"])
def test_validation_and_desktop_cant_be_turned_off(superstore_twb, tmp_path, flag):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path), flag])
    assert exit_.value.code == 2  # argparse: unrecognized argument


def test_the_rounds_are_a_setting_of_the_run(monkeypatch, superstore_twb, tmp_path, unavailable_chat):
    import json

    _tools_present(monkeypatch)
    monkeypatch.setattr(cli, "build_chat_model", lambda: unavailable_chat(answers=1))
    seen = {}

    def stop_at_once(_input, _out, context):
        seen["rounds"] = context.max_rounds
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "migrate", stop_at_once)
    out_dir = tmp_path / "out"

    assert cli.main(["migrate", str(superstore_twb), "--out", str(out_dir), "--refine", "--rounds", "2", "--quiet"]) == cli.INTERRUPTED
    assert seen["rounds"] == 2
    assert json.loads((out_dir / ".t2pbi" / "run.json").read_text(encoding="utf-8"))["rounds"] == 2


def test_a_stop_asked_from_outside_stops_the_run_as_ctrl_c_does(monkeypatch, capsys, superstore_twb, tmp_path,
                                                               unavailable_chat):
    """The UI's "Stop now" (t2pbi.control): the heartbeat sees the request and interrupts the run;
    the CLI says it stopped, saved, and how to carry it on, and exits 130."""

    import json
    import time

    from t2pbi import control

    _tools_present(monkeypatch)
    monkeypatch.setattr(cli, "build_chat_model", lambda: unavailable_chat(answers=1))
    monkeypatch.setattr(control, "BEAT", 0.02)
    out_dir = tmp_path / "out"

    def a_long_step(_input, out, _context):
        control.request_stop(out)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            time.sleep(0.01)
        pytest.fail("the stop request didn't stop the run")

    monkeypatch.setattr(cli, "migrate", a_long_step)

    assert cli.main(["migrate", str(superstore_twb), "--out", str(out_dir), "--quiet"]) == cli.INTERRUPTED
    err = capsys.readouterr().err
    assert "t2pbi stopped at your request." in err and f't2pbi resume "{out_dir.resolve()}"' in err
    record = json.loads((out_dir / ".t2pbi" / "process.json").read_text(encoding="utf-8"))
    assert record["exit_code"] == cli.INTERRUPTED and record["ended"]


def test_more_rounds_raise_the_round_limit_from_where_the_run_ended(monkeypatch, capsys, book1_sheets_twb, tmp_path,
                                                                    scripted_agent_chat, fake_desktop, unavailable_chat):
    """``resume --more-rounds N`` on a finished run: its last round plus N, written to run.json
    before it goes on. Refused while Desktop shows the project, and with --finish."""

    import json

    from t2pbi.graph import MigrationContext, migrate, nodes

    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    out_dir = tmp_path / "out"
    (out_dir / ".t2pbi").mkdir(parents=True)
    settings = out_dir / ".t2pbi" / "run.json"
    settings.write_text(json.dumps({"input": str(book1_sheets_twb), "out": str(out_dir), "refine": True, "rounds": 1,
                                    "budget": None}), encoding="utf-8")
    context = MigrationContext(chat_model=scripted_agent_chat(scripts=[["NO CHANGE: round 1"]]), refine=True,
                               max_rounds=1, round_size=1, max_translation_attempts=1, pausable=True)
    assert migrate(book1_sheets_twb, out_dir, context).paused is None

    _tools_present(monkeypatch)
    monkeypatch.setattr(cli, "build_chat_model", lambda: unavailable_chat(answers=1))
    asked = {}

    def stop_at_once(_out, context, action):
        asked.update(action, limit=context.max_rounds)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "resume", stop_at_once)
    pid = fake_desktop.open_report(next(out_dir.glob("*.pbip")))
    assert cli.main(["resume", str(out_dir), "--more-rounds", "2", "--quiet"]) == 2
    assert "Can't add rounds: Power BI Desktop has " in capsys.readouterr().err
    fake_desktop.close(pid)
    assert cli.main(["resume", str(out_dir), "--more-rounds", "2", "--finish"]) == 2
    assert "--more-rounds and --finish ask for opposite things" in capsys.readouterr().err
    assert json.loads(settings.read_text(encoding="utf-8"))["rounds"] == 1 and not asked

    assert cli.main(["resume", str(out_dir), "--problem", "x::y", "--quiet"]) == 2
    assert "--problem picks the problems for --more-rounds" in capsys.readouterr().err
    assert cli.main(["resume", str(out_dir), "--more-rounds", "2", "--problem", "x::y", "--quiet"]) == 2
    assert "Can't add rounds: no problem 'x::y' is on the run's list" in capsys.readouterr().err
    assert json.loads(settings.read_text(encoding="utf-8"))["rounds"] == 1 and not asked

    assert cli.main(["resume", str(out_dir), "--more-rounds", "2", "--quiet"]) == cli.INTERRUPTED
    assert asked == {"action": "more_rounds", "rounds": 2, "add_budget": None, "problems": [], "limit": 3}
    assert json.loads(settings.read_text(encoding="utf-8"))["rounds"] == 3

    from t2pbi.graph.pipeline import saved_run
    from t2pbi.refine.problems import rank

    pick = rank(saved_run(out_dir).values["problems"])[0].key
    assert cli.main(["resume", str(out_dir), "--more-rounds", "1", f"--problem={pick}", "--quiet"]) == cli.INTERRUPTED
    assert asked["problems"] == [pick]
