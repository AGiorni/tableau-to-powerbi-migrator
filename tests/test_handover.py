"""The handover brief and the problem ledger a run leaves beside the project (write_handover)."""

from __future__ import annotations

import csv
from pathlib import Path

from t2pbi.graph import MigrationContext, migrate, nodes


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


def test_a_refined_run_leaves_a_brief_a_developer_can_pick_up(book1_sheets_twb, tmp_path, monkeypatch,
                                                               scripted_agent_chat, fake_desktop):
    """One round in which the agent sets its first target aside with a reason: the brief says what
    each page is for (or that it wasn't assessed), the data and the model (the measures the
    translator left BLANK()), what is still open and why, and what the round did."""

    _no_validators(monkeypatch)
    chat = scripted_agent_chat(scripts=[["NO CHANGE: needs a person.\nSKIPPED 1: Tableau computes it per mark"]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=1, round_size=1, max_translation_attempts=1)

    result = migrate(book1_sheets_twb, tmp_path, context)

    brief = (tmp_path / "handover.md").read_text(encoding="utf-8")
    for heading in ("## 1. Summary", "## 2. Pages", "## 3. Data", "## 4. Model", "## 5. Still open",
                    "## 6. What refinement changed", "## 7. The first pass's known gaps", "## 8. How to continue"):
        assert heading in brief
    assert "1 round(s); the project ends on round 1" in brief
    assert "no Tableau screenshot of it was given" in brief  # no screenshots in this run
    assert "**profit ratio** (measure, table Orders) — **untranslated**" in brief  # the translator never answered
    assert "set aside: skipped: Tableau computes it per mark" in brief  # why the accelerator didn't fix it
    assert "**Round 1**" in brief and "NO CHANGE: needs a person" not in brief  # its summary, not its raw report
    assert "needs a person. Resolved" in brief  # one full stop, though the summary brought its own

    with (tmp_path / "problems.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert rows and all(r["status"] in ("open", "resolved", "set aside") for r in rows)
    skipped = next(r for r in rows if r["status"] == "set aside")
    assert skipped["targeted_in_rounds"] == "1" and skipped["agent_said"] == "round 1: SKIPPED: Tableau computes it per mark"
    assert any(i.message.startswith("Handover written") for i in result.report.issues)


def test_a_first_pass_without_refinement_still_gets_a_brief(book1_sheets_twb, tmp_path, monkeypatch, fake_desktop):
    from t2pbi.llm import NoAnswerChat

    _no_validators(monkeypatch)

    migrate(book1_sheets_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), max_translation_attempts=1))

    brief = (tmp_path / "handover.md").read_text(encoding="utf-8")
    assert "**Refinement:** not run" in brief and "Refinement didn't run" in brief
    assert Path(tmp_path / "problems.json").read_text(encoding="utf-8").strip() == "[]"
