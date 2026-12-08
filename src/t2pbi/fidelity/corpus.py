"""Evidence for one corpus workbook: everything needed to tell what the first pass got wrong.

``scripts/fidelity.py --local [--render]`` writes one folder per workbook under
``<out>/local/<name>/``::

    project/            the migrated .pbip (first pass only: never refined)
    crash.json          only if the migration raised: the error and its traceback (nothing else)
    report.json         the migration report's issues
    errors.json         ERROR issues still in the project (MigrationResult.errors)
    validate.json       the validators' findings: PBIR (with the offending file), TMDL, references
    derived.json        the checks derived from the workbook itself, per sheet
    pages.json          Tableau sheet -> Power BI page -> the Tableau screenshots and the capture
    desktop.json        (--render) did it open, did the data load, the error if not
    data_facts.json     (--render) visuals that show no data, from the model engine
    powerbi/<page>.png  (--render) each page, captured once it stopped changing

The pictures aren't judged here: whoever reads the folder compares them with the screenshots.
This is an evaluator. It migrates through :func:`t2pbi.graph.migrate`, never around it.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from t2pbi.fidelity.data import DataFact
from t2pbi.fidelity.expectations import WorkbookExpectations
from t2pbi.fidelity.project import Project
from t2pbi.fidelity.references import match_screenshots
from t2pbi.fidelity.structural import CheckResult
from t2pbi.graph import MigrationContext, MigrationResult
from t2pbi.mapping.report import IssueSeverity

_VALIDATOR_STAGES = ("tmdl", "pbir")


def first_pass_context(chat_model: Any | None, callbacks: tuple[Any, ...] = ()) -> MigrationContext:
    """The context every corpus run uses: the first pass alone, validators on, packaged data.

    ``refine=False`` is spelled out: the evidence is about the first pass, and a refined project
    would hide what it got wrong.
    """

    return MigrationContext(
        chat_model=chat_model,
        refine=False,
        run_output_validation=True,
        use_desktop=False,  # scoring is offline; --render opens each project in Desktop itself
        use_packaged_data=True,  # Tableau Public sources are unreachable: the extract is the data
        callbacks=callbacks,
    )


def assert_first_pass_only(result: MigrationResult) -> None:
    """Fail loudly if anything in the run came from refinement."""

    refined = [i for i in result.report.issues if i.stage == "refine"]
    if refined:
        raise RuntimeError(f"corpus run was refined ({len(refined)} refine issue(s)); evidence must be first pass only")


def validator_findings(result: MigrationResult, pbip_path: Path) -> dict:
    """What the validators said, with each PBIR diagnostic's file; a tool that didn't run says so."""

    issues = [i for i in result.report.issues if i.stage in _VALIDATOR_STAGES]
    available = {
        stage: not any(i.object_name == "validator" and "wasn't validated" in i.message for i in issues if i.stage == stage)
        for stage in _VALIDATOR_STAGES
    }
    pbir: list[dict] = []
    if available["pbir"]:
        # The graph's issues drop the file a diagnostic points at; ask once more for the full payload.
        from t2pbi.validate.pbir_cli import iter_diagnostics, run_pbir_validation

        raw = run_pbir_validation(pbip_path)
        if raw is not None:
            pbir = [{**d, "severity": d["severity"].value} for d in iter_diagnostics(raw)]
    return {
        "tools": available,
        "pbir": pbir,
        "tmdl": [_issue(i) for i in issues if i.stage == "tmdl" and i.severity is not IssueSeverity.INFO],
        "references": [_issue(i) for i in issues if i.stage == "pbir" and i.object_name == "REFERENCE"],
    }


def write_evidence(
    folder: Path,
    result: MigrationResult,
    derived: list[CheckResult],
    expected: WorkbookExpectations,
    screenshots: Path,
) -> None:
    """Write everything that doesn't need Desktop."""

    folder.mkdir(parents=True, exist_ok=True)
    _dump(folder / "report.json", [_issue(i) for i in result.report.issues])
    _dump(folder / "errors.json", result.errors)
    _dump(folder / "validate.json", validator_findings(result, result.pbip_path))
    _dump(folder / "derived.json", [asdict(r) for r in derived])
    write_pages(folder, expected, screenshots)


def write_pages(folder: Path, expected: WorkbookExpectations, screenshots: Path, captures: dict | None = None) -> None:
    """Pair each sheet's Tableau screenshots with its Power BI page and capture."""

    references = match_screenshots(screenshots, [s.name for s in expected.sheets])
    pages = []
    for sheet in expected.sheets:
        capture = (captures or {}).get(sheet.page_name)
        pages.append({
            "sheet": sheet.name,
            "kind": sheet.kind,
            "page": sheet.page_name,
            "tableau": [str(p) for p in references.images.get(sheet.name, [])],
            "powerbi": str(capture.path) if capture else None,
            "settled": capture.settled if capture else None,
        })
    _dump(folder / "pages.json", {
        "pages": pages,
        "screenshot_folders_matching_no_sheet": references.unmatched,
        "ambiguous": references.ambiguous,
        "loose_images": references.loose,
    })


async def render_evidence(folder: Path, pbip_path: Path, project: Project) -> tuple[dict, list[DataFact], dict]:
    """Open the project in Desktop, load its data, find the visuals without data and capture every
    page. Never raises: a project that doesn't open, or whose data doesn't load, is evidence too
    (``desktop.json``). Returns (desktop status, data facts, page name -> capture)."""

    from t2pbi.desktop import bridge
    from t2pbi.desktop.session import desktop_session
    from t2pbi.fidelity.data import data_facts

    status: dict = {"opened": False, "refreshed": False, "error": None, "refresh_error": None}
    facts: list[DataFact] = []
    captures: dict = {}
    try:
        async with desktop_session(pbip_path, refresh=False) as desktop:
            status["opened"] = True
            try:
                await desktop.server.refresh()
                status["refreshed"] = True
            except Exception as exc:  # noqa: BLE001 - a refresh error is the finding
                status["refresh_error"] = f"{type(exc).__name__}: {exc}"
            if status["refreshed"]:
                facts = await data_facts(project, desktop.query)
            captures = desktop.screenshot_pages(folder / "powerbi")
    except Exception as exc:  # noqa: BLE001 - a project that doesn't open is the finding
        status["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        bridge.close_all()  # only Desktops this process launched
    status["pages"] = {name: {"path": str(c.path), "settled": c.settled, "change": round(c.change, 4),
                              "own_desktop": c.own_desktop, "slow_visuals": [asdict(load) for load in c.load_times]}
                       for name, c in captures.items()}
    _dump(folder / "desktop.json", status)
    _dump(folder / "data_facts.json", [asdict(f) for f in facts])
    return status, facts, captures


def record_crash(folder: Path, exc: BaseException) -> dict:
    """Write ``crash.json`` for a migration that raised (the worst outcome: no project at all)."""

    import traceback

    folder.mkdir(parents=True, exist_ok=True)
    crash = {"error": f"{type(exc).__name__}: {exc}",
             "traceback": "".join(traceback.format_exception(exc))[-6000:]}
    _dump(folder / "crash.json", crash)
    return crash


def _issue(issue) -> dict:
    return {"severity": issue.severity.value, "stage": issue.stage, "object": issue.object_name,
            "message": issue.message, "detail": issue.detail}


def _dump(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
