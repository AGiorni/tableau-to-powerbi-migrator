"""``t2pbi check``: every piece a run needs, listed at once with how to get it."""

from __future__ import annotations

from pathlib import Path

import pytest

from t2pbi import check, cli

_VERSIONS = {
    "git": "git version 2.50.1.windows.1\n",
    "node": "v22.18.0\n",
    "dotnet": "Microsoft.AspNetCore.App 8.0.19 [C:\\dotnet]\nMicrosoft.NETCore.App 8.0.19 [C:\\dotnet]\n",
}


@pytest.fixture(autouse=True)
def _a_ready_machine(monkeypatch, tmp_path):
    """Everything present, faked; each test takes one piece away. No real tool or LLM is called."""

    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "no.env"))
    for name in ("PBI_DESKTOP_PATH", "T2PBI_AZURE_OPENAI_API_KEY", "T2PBI_PRICE_INPUT",
                 "T2PBI_PRICE_CACHED_INPUT", "T2PBI_PRICE_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("T2PBI_AZURE_OPENAI_ENDPOINT", "https://secret-endpoint.example")
    monkeypatch.setenv("T2PBI_AZURE_OPENAI_DEPLOYMENT", "secret-deployment")
    monkeypatch.setattr(check, "_output", lambda argv: _VERSIONS.get(argv[0]))
    monkeypatch.setattr(check.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    monkeypatch.setattr(check, "missing_validators", list)
    monkeypatch.setattr(check, "missing_desktop", list)
    monkeypatch.setattr(check.sys, "platform", "win32")
    store = Path("C:/Program Files/WindowsApps/Microsoft.MicrosoftPowerBIDesktop_2.161/bin/PBIDesktop.exe")
    monkeypatch.setattr(check.bridge, "desktop_installed", lambda: store)
    monkeypatch.setattr(check, "_installed", lambda _module: True)
    page = tmp_path / "index.html"
    page.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(check, "_UI_PAGE", page)
    monkeypatch.setattr(check, "build_chat_model", lambda config: object())
    monkeypatch.setattr(check, "check_available", lambda _model: None)


def _by_name(checks) -> dict[str, check.Check]:
    return {c.name: c for c in checks}


def test_a_ready_machine_passes_and_says_what_to_do_next(capsys):
    assert cli.main(["check"]) == 0

    out = capsys.readouterr().out
    assert "MISSING" not in out
    assert "Power BI Desktop: the Microsoft Store version" in out
    assert out.rstrip().endswith("then: t2pbi ui")


def test_everything_missing_is_listed_at_once_each_with_how_to_get_it(monkeypatch, capsys):
    monkeypatch.setattr(check, "missing_validators", lambda: ["the TMDL validator: dotnet publish tools/tmdl-validate"])
    monkeypatch.setattr(check, "missing_desktop", lambda: ["the Desktop Bridge CLI (powerbi-desktop): npm ci in tools/"])
    monkeypatch.setattr(check.bridge, "desktop_installed", lambda: None)
    monkeypatch.delenv("T2PBI_AZURE_OPENAI_ENDPOINT")

    assert cli.main(["check"]) == 1

    out = capsys.readouterr().out
    assert "MISSING   the TMDL validator: dotnet publish tools/tmdl-validate" in out
    assert "MISSING   the Desktop Bridge CLI (powerbi-desktop): npm ci in tools/" in out
    assert "MISSING   Power BI Desktop: winget install Microsoft.PowerBI" in out
    assert "MISSING   Azure OpenAI: set T2PBI_AZURE_OPENAI_ENDPOINT" in out
    assert "4 required piece(s) missing" in out


def test_optional_pieces_dont_stop_a_run(monkeypatch):
    # Without the UI, the Hyper API, prices or a .env, runs still work: from the CLI, without a
    # budget, on settings from the environment.
    monkeypatch.setattr(check, "_installed", lambda _module: False)
    monkeypatch.setattr(check, "_UI_PAGE", Path("nowhere/index.html"))

    checks = check.run_checks(offline=True)

    assert {c.name for c in checks if not c.ok} == {
        "the supervisor UI's packages, for t2pbi ui", "the supervisor UI's page, for t2pbi ui",
        "Tableau's Hyper API, for --use-packaged-data", "the model's prices, for a budget", "settings (.env)",
    }
    assert check.ready(checks)


def test_without_the_ui_the_next_step_is_the_cli(monkeypatch):
    monkeypatch.setattr(check, "_installed", lambda module: module != "fastapi")

    checks = check.run_checks(offline=True)

    ui = _by_name(checks)["the supervisor UI's packages, for t2pbi ui"]
    assert not ui.ok and not ui.required and ui.detail == 'pip install -e ".[ui]"'
    assert check.ready(checks)
    assert check.render(checks).rstrip().endswith("then: t2pbi migrate <workbook> --out <folder>")


def test_offline_makes_no_call_to_the_llm(monkeypatch):
    monkeypatch.setattr(check, "check_available", lambda _model: pytest.fail("the LLM was called"))

    names = [c.name for c in check.run_checks(offline=True)]

    assert "Azure OpenAI configured" in names and "Azure OpenAI answers a test call" not in names


def test_an_llm_that_doesnt_answer_is_missing(monkeypatch):
    monkeypatch.setattr(check, "check_available", lambda _model: "401 Unauthorized")

    answer = _by_name(check.run_checks())["Azure OpenAI answers a test call"]

    assert not answer.ok and answer.required and answer.detail == "401 Unauthorized"


def test_no_settings_value_is_printed(monkeypatch, capsys):
    monkeypatch.setenv("T2PBI_AZURE_OPENAI_API_KEY", "secret-key")

    cli.main(["check"])

    out = capsys.readouterr().out
    assert "Azure OpenAI configured: with a key" in out
    assert "secret" not in out


def test_old_tools_are_missing(monkeypatch):
    versions = {**_VERSIONS, "node": "v18.20.0\n", "dotnet": "Microsoft.NETCore.App 9.0.8 [C:\\dotnet]\n"}
    monkeypatch.setattr(check, "_output", lambda argv: versions.get(argv[0]))

    checks = _by_name(check.run_checks(offline=True))

    assert not checks["Node.js 18.20.0"].ok and "20.19+ or 22.12+" in checks["Node.js 18.20.0"].detail
    assert not checks[".NET 8 runtime"].ok  # built for .NET 8: the 9 runtime doesn't run it


def test_a_stale_desktop_path_is_ignored_as_runs_ignore_it(monkeypatch, tmp_path):
    # A Store update renames its folder; a run then looks Desktop up instead (bridge.desktop_exe).
    monkeypatch.setenv("PBI_DESKTOP_PATH", str(tmp_path / "gone" / "PBIDesktop.exe"))

    desktop = _by_name(check.run_checks(offline=True))["Power BI Desktop"]

    assert desktop.ok and "the Microsoft Store version" in desktop.detail
    assert "PBI_DESKTOP_PATH names no file" in desktop.detail and str(tmp_path) not in desktop.detail
