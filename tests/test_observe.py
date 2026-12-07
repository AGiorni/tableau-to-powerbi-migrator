"""Watching a run: the live log, and the opt-in Phoenix tracing (no server needed here)."""

from __future__ import annotations

import io
import json

from t2pbi.graph import MigrationContext, migrate, nodes
from t2pbi.observe import LiveLog
from t2pbi.observe import phoenix as phoenix_module

KPI = "Key Performance Indicators"


def _retitle(results: list[str]) -> dict:
    data = json.loads(results[-1])
    title = data["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]
    title["Value"] = "'Executive Overview - Profitability'"
    return {"visual": KPI, "page_name": KPI, "content": json.dumps(data)}


def test_the_live_log_follows_steps_agent_calls_and_decisions(book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat,
                                                              first_pass_without, fake_desktop):
    first_pass_without(titles=[KPI])  # a problem for the agent to fix
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])
    chat = scripted_agent_chat(scripts=[[
        ("read_visual", {"visual": KPI, "page_name": KPI}), ("write_visual", _retitle), "CHANGED: set the title",
    ]])
    out = io.StringIO()
    context = MigrationContext(
        chat_model=chat, refine=True, max_rounds=1, max_translation_attempts=1,
        callbacks=(LiveLog(stream=out, max_round_steps=60),),
    )

    migrate(book1_sheets_twb, tmp_path, context)

    log = out.getvalue().splitlines()
    starts = [line[2:] for line in log if line.startswith("> ")]
    assert starts[0] == "ingest" and starts[-1] == "finalize_refine"
    assert "route_refine" not in starts  # routers aren't steps
    assert any(step.startswith("fix_round: round 1 (") and step.endswith(" problem(s))") for step in starts)
    assert "    model call 1/60" in log
    assert f"      -> read_visual(visual='{KPI}', page_name='{KPI}')" in log
    assert any(line.startswith("      <- read_visual: ") and line.endswith(" characters") for line in log)
    # A whole visual.json is shown by its size, not printed.
    assert any(line.startswith(f"      -> write_visual(visual='{KPI}', page_name='{KPI}', content=<") for line in log)
    assert any("Validation: no errors." in line for line in log)
    assert any(line.startswith("  * problems: Found ") for line in log)  # the list at the start
    assert any(line.startswith("  * round 1: Round 1: ") and "resolved" in line for line in log)  # and after the round
    assert any(line.startswith("  done fix_round (") and "model call(s)" in line for line in log)


def test_the_live_log_never_breaks_a_run_on_an_unprintable_character():
    class Cp1252(io.StringIO):
        encoding = "cp1252"

    out = Cp1252()
    LiveLog(stream=out)._print("title “Executive Overview – Profitability” → ✓")
    assert out.getvalue().startswith("title ")  # printed, with what cp1252 can't show replaced


def test_phoenix_tracing_is_off_unless_asked_for(monkeypatch, tmp_path):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.delenv("T2PBI_PHOENIX", raising=False)
    monkeypatch.setattr(phoenix_module, "_enabled_at", None)
    assert phoenix_module.enable_phoenix() is None


def test_phoenix_tracing_is_skipped_when_no_server_listens(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("T2PBI_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("T2PBI_PHOENIX", "true")
    monkeypatch.setenv("T2PBI_PHOENIX_ENDPOINT", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.setattr(phoenix_module, "_enabled_at", None)
    monkeypatch.setattr(phoenix_module, "_reachable", lambda _endpoint: False)

    assert phoenix_module.enable_phoenix() is None
    message = capsys.readouterr().err
    assert "no Phoenix is listening" in message or "tracing packages are missing" in message
