"""The CLI's own checks: what it refuses before a migration starts."""

from __future__ import annotations

import pytest

from t2pbi import cli


@pytest.fixture(autouse=True)
def _no_env_file(monkeypatch, tmp_path):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "no.env"))


def test_a_run_without_the_validators_is_refused(monkeypatch, capsys, superstore_twb, tmp_path):
    monkeypatch.setattr(cli, "missing_validators", lambda: ["the TMDL validator: build it"])
    monkeypatch.setattr(cli, "build_chat_model", lambda: pytest.fail("the LLM is asked for after the validators"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path)]) == 2
    assert "t2pbi needs its validators; install the TMDL validator: build it." in capsys.readouterr().err
    assert not any(tmp_path.iterdir())  # nothing written


def test_a_run_without_desktops_tools_is_refused(monkeypatch, capsys, superstore_twb, tmp_path):
    """Every run opens the project in Power BI Desktop, so its tools are required up front."""

    monkeypatch.setattr(cli, "missing_validators", list)
    monkeypatch.setattr(cli, "missing_desktop", lambda: ["the Desktop Bridge CLI (powerbi-desktop): npm ci in tools/"])
    monkeypatch.setattr(cli, "build_chat_model", lambda: pytest.fail("the LLM is asked for after Desktop"))

    assert cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path)]) == 2
    assert ("t2pbi opens every project in Power BI Desktop; it needs the Desktop Bridge CLI (powerbi-desktop): "
            "npm ci in tools/.") in capsys.readouterr().err
    assert not any(tmp_path.iterdir())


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
    assert not any(tmp_path.iterdir())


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
