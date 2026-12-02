"""Corpus evidence (``scripts/fidelity.py --local``): the folder layout, first pass only, and a
project Desktop can't open recorded rather than raised. No Desktop needed: it is faked."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from t2pbi.fidelity import corpus, read_project, score_structural
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.graph import MigrationResult, migrate
from t2pbi.ingest import load_workbook
from t2pbi.llm import NoAnswerChat
from t2pbi.mapping.report import IssueSeverity, MigrationReport
from t2pbi.parse import parse_workbook

_BOOK1 = Path(__file__).resolve().parents[1] / "samples" / "Book1"


def test_corpus_context_is_first_pass_only():
    context = corpus.first_pass_context(NoAnswerChat())
    assert context.refine is False
    assert context.run_output_validation is True
    assert context.use_packaged_data is True


def test_a_refined_result_is_refused(tmp_path):
    report = MigrationReport()
    report.add(IssueSeverity.INFO, "refine", "workspace", "baseline")
    result = MigrationResult(pbip_path=tmp_path / "x.pbip", model=None, report=report)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="first pass only"):
        corpus.assert_first_pass_only(result)


def test_evidence_folder_layout(tmp_path):
    book = _BOOK1 / "Book1.twb"
    evidence = tmp_path / "Book1"
    result = migrate(book, evidence / "project", corpus.first_pass_context(NoAnswerChat()))
    corpus.assert_first_pass_only(result)
    expected = derive_expectations(parse_workbook(load_workbook(book)), book.name)
    derived = score_structural(expected, read_project(evidence / "project"))

    corpus.write_evidence(evidence, result, derived, expected, _BOOK1 / "screenshots")

    for name in ("report.json", "errors.json", "validate.json", "derived.json", "pages.json"):
        assert (evidence / name).is_file(), name
    validate = json.loads((evidence / "validate.json").read_text(encoding="utf-8"))
    assert set(validate) == {"tools", "pbir", "tmdl", "references"}
    assert set(validate["tools"]) == {"tmdl", "pbir"}
    pages = json.loads((evidence / "pages.json").read_text(encoding="utf-8"))["pages"]
    by_sheet = {p["sheet"]: p for p in pages}
    # Book1's screenshots are matched to their sheets; nothing is captured without Desktop.
    assert any(p["tableau"] for p in pages)
    assert all(p["powerbi"] is None for p in pages)
    assert len(by_sheet) == len(expected.sheets)


def test_a_crash_is_recorded(tmp_path):
    try:
        raise OSError("[Errno 22] Invalid argument: 'tables/A | B.tmdl'")
    except OSError as exc:
        crash = corpus.record_crash(tmp_path / "wb", exc)
    saved = json.loads((tmp_path / "wb" / "crash.json").read_text(encoding="utf-8"))
    assert saved == crash and crash["error"].startswith("OSError") and "Traceback" in crash["traceback"]


def test_a_project_desktop_cannot_open_is_recorded_not_raised(tmp_path, monkeypatch):
    from t2pbi.desktop import bridge, session

    @asynccontextmanager
    async def failing_session(pbip, refresh=True):
        raise bridge.BridgeError("No new Desktop opened x.pbip within 300s")
        yield  # pragma: no cover

    monkeypatch.setattr(session, "desktop_session", failing_session)
    project = read_project(_BOOK1)  # no pages: never queried
    status, facts, captures = asyncio.run(corpus.render_evidence(tmp_path, tmp_path / "x.pbip", project))

    assert status["opened"] is False and "No new Desktop" in status["error"]
    assert facts == [] and captures == {}
    saved = json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))
    assert saved["error"] == status["error"]
