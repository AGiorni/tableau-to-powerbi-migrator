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


def test_validation_cant_be_turned_off(superstore_twb, tmp_path):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["migrate", str(superstore_twb), "--out", str(tmp_path), "--no-validate"])
    assert exit_.value.code == 2  # argparse: unrecognized argument
