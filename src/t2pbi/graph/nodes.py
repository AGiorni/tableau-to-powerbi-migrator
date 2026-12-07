"""Graph nodes and routers.

Nodes are thin: each reads the state, delegates the real work to the ingest / parse / mapping /
validate / emit layers, and returns a partial state update. Issues a node finds are returned in
``issues`` (appended by the state's reducer), never written anywhere else.

Routers decide which edge to follow. They read the state and the run context and return a route
label; the labels are mapped to nodes in :mod:`t2pbi.graph.pipeline`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from langgraph.runtime import Runtime

from t2pbi.desktop import bridge
from t2pbi.desktop.refusal import DesktopRefusal, describe_refusal
from t2pbi.desktop.session import broken_measures, check_model_dax, load_data, query_data_facts
from t2pbi.emit import assemble_pbip
from t2pbi.fidelity import read_project, score_structural
from t2pbi.fidelity.data import DATA_CHECK
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.fidelity.expectations import SheetExpectation
from t2pbi.fidelity.project import Project
from t2pbi.fidelity.references import match_screenshots
from t2pbi.graph.state import MigrationContext, MigrationState
from t2pbi.ingest import extracts, load_workbook
from t2pbi.ir.powerbi_ir import PBIMeasure
from t2pbi.ir.tableau_ir import strip_brackets
from t2pbi.mapping import expression_translator, model_mapper, visual_mapper
from t2pbi.mapping.report import IssueSeverity, MigrationReport
from t2pbi.mapping.visual_router_llm import LLMVisualRouter
from t2pbi.parse import parse_workbook
from t2pbi.refine import pictures
from t2pbi.refine.agent import (
    build_brief,
    build_project_brief,
    make_tools,
    run_agent,
    tableau_facts,
)
from t2pbi.refine.model_files import ModelFiles, model_fingerprint, report_fingerprint
from t2pbi.refine.report_files import ReportFileError, ReportFiles
from t2pbi.refine.review import (
    ENGINE_CHECK,
    OPENS,
    REFRESH_FAILED,
    derived_failures,
    engine_failures,
    failures,
    is_engine_key,
    judge_verdict,
    report_errors,
    validator_failures,
)
from t2pbi.refine.worklist import PROJECT, RefineOutcome, build_work_list, project_item
from t2pbi.refine.workspace import Workspace
from t2pbi.validate import tmdl_cli
from t2pbi.validate.model_engine import engine_message
from t2pbi.validate.pbir_cli import iter_findings, run_pbir_validation
from t2pbi.validate.report_refs import check_report_references

# --------------------------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------------------------


def ingest(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Read the .twb/.twbx and parse it into the Tableau IR.

    The graph's entry, so it also enforces what every run needs: a chat model. t2pbi has no
    no-LLM mode; tests and offline scoring pass ``t2pbi.llm.NoAnswerChat``. Refinement also needs
    the validators and Power BI Desktop, whose evidence decides what is kept.
    """

    context = runtime.context
    if context.chat_model is None:
        raise ValueError(
            "t2pbi needs an LLM: configure Azure OpenAI (T2PBI_AZURE_OPENAI_ENDPOINT and "
            "T2PBI_AZURE_OPENAI_DEPLOYMENT in .env)."
        )
    if context.refine and not (context.run_output_validation and context.use_desktop):
        raise ValueError("Refinement needs the validators and Power BI Desktop: their evidence decides what is kept.")
    workbook = parse_workbook(load_workbook(state.input_path))
    report = MigrationReport()
    if not runtime.context.use_packaged_data and extracts.packaged_extracts(workbook, state.input_path):
        report.add(
            IssueSeverity.INFO, "ingest", "extract",
            "The package also carries its data as a Tableau extract. The model keeps the workbook's "
            "own connections (the live source); for a preview with the packaged data instead, run "
            "with --use-packaged-data.",
        )
    return {"workbook": workbook, "issues": report.issues}


def unpack_extracts(state: MigrationState) -> dict:
    """Write the data a packaged workbook carries (its Tableau extracts) as CSV in the output
    folder, so the model loads it instead of the workbook's own connections. Opt-in
    (``route_packaged_data``): a snapshot never refreshes, so a real migration keeps the live
    source. A ``.twb``, or a package without extracts, is left as it is."""

    assert state.workbook is not None
    report = MigrationReport()
    try:
        exported = extracts.export_extracts(state.workbook, state.input_path, state.out_dir)
    except extracts.ExtractsUnavailable as exc:
        report.add(
            IssueSeverity.WARNING, "ingest", "extract",
            f"Data not unpacked: {exc}. The model keeps the workbook's own connections, which point "
            "at its author's files, so the report opens without data.",
        )
        return {"issues": report.issues}
    except Exception as exc:  # noqa: BLE001 - a damaged extract degrades to the workbook's own connections
        report.add(IssueSeverity.WARNING, "ingest", "extract", f"Data not unpacked: {type(exc).__name__}: {exc}.")
        return {"issues": report.issues}
    captions = {ds.name: ds.display_name for ds in state.workbook.datasources}
    out = Path(state.out_dir).resolve()
    for ds_name, tables in exported.items():
        for name, table in tables.items():
            report.add(
                IssueSeverity.INFO, "ingest", captions.get(ds_name, ds_name),
                f"Unpacked the workbook's extract table {name!r}: {table.rows:,} rows to "
                f"{Path(table.path).relative_to(out).as_posix()}.",
            )
    return {"extracts": exported, "issues": report.issues}


def map_model(state: MigrationState) -> dict:
    """Tableau IR -> Power BI semantic model; calculated fields become pending measures."""

    assert state.workbook is not None
    report = MigrationReport()
    result = model_mapper.map_model(state.workbook, report, state.extracts)
    return {
        "model": result.model,
        "pending_expressions": result.pending_expressions,
        "issues": report.issues,
    }


def translate_expressions(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Ask the LLM for DAX for every pending calculated field.

    On a repair pass, each field's previous rejection reasons are sent along as feedback.
    """

    assert state.model is not None and state.workbook is not None
    chat = runtime.context.chat_model
    schema = expression_translator.schema_context(
        state.model, state.workbook.display_names(), state.workbook.ambiguous_names()
    )
    views = expression_translator.view_contexts(state.workbook, state.model)
    translations = {
        key: expression_translator.translate_calc(
            calc,
            owning_table=key.split("::", 1)[0],
            schema_context=schema,
            chat_model=chat,
            feedback=state.dax_feedback.get(key),
            view_context=views.get(strip_brackets(calc.name)),
        )
        for key, calc in state.pending_expressions.items()
    }
    return {
        "dax_candidates": {key: t.dax for key, t in translations.items()},
        "provider_errors": {key: t.error for key, t in translations.items() if t.error},
        "translation_attempts": state.translation_attempts + 1,
    }


def validate_expressions(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Accept valid candidates into the model; keep rejected ones pending with feedback.

    When the attempt budget is spent, whatever is still pending is reported as an error and
    stays ``BLANK()``.
    """

    assert state.model is not None
    model = state.model.model_copy(deep=True)
    # Calculations become measures, or calculated columns when they are row-level.
    measures = {
        f"{table.name}::{target.name}": target
        for table in model.tables
        for target in [*table.measures, *(c for c in table.columns if c.expression is not None)]
    }
    report = MigrationReport()
    pending, feedback = {}, {}

    for key, calc in state.pending_expressions.items():
        measure = measures.get(key)
        if measure is None:
            continue
        dax = expression_translator.fix_measure_references(state.dax_candidates.get(key), model)
        check = expression_translator.check_dax(dax, model, own=key)
        if not check.accepted:
            # A failed model call is the real reason, not "empty answer": say so in the report.
            error = state.provider_errors.get(key)
            reasons = [f"The model call failed: {error}"] if error else check.rejections
            pending[key], feedback[key] = calc, reasons
            continue

        measure.expression = expression_translator.typed_column_dax(dax or "", measure)
        measure.description = None
        report.add(
            IssueSeverity.INFO,
            "expression",
            calc.display_name,
            "Translated Tableau calc to DAX.",
            detail=f"{calc.formula}  =>  {measure.expression}",
        )
        for warning in check.reference_warnings:
            report.add(
                IssueSeverity.WARNING,
                "expression",
                calc.display_name,
                f"Translated DAX references something not in the model: {warning}",
            )

    untranslated = dict(state.untranslated)
    if pending and state.translation_attempts >= runtime.context.max_translation_attempts:
        for key, calc in pending.items():
            report.add(
                IssueSeverity.ERROR,
                "expression",
                calc.display_name,
                "Could not produce valid DAX after retries; left as BLANK().",
                detail=f"{calc.formula} | last errors: {'; '.join(feedback[key])}",
            )
            untranslated[key] = "measure" if isinstance(measures[key], PBIMeasure) else "column"
        pending, feedback = {}, {}

    return {
        "model": model,
        "untranslated": untranslated,
        "pending_expressions": pending,
        "dax_feedback": feedback,
        "dax_candidates": {},
        "provider_errors": {},
        "issues": report.issues,
    }


def map_visuals(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Worksheets -> visuals; dashboards and the worksheets Tableau viewers can open -> report
    pages. Unmatched worksheets go to the LLM router."""

    assert state.workbook is not None and state.model is not None
    report = MigrationReport()
    router = LLMVisualRouter(runtime.context.chat_model)
    pages = visual_mapper.map_visuals(state.workbook, state.model, report, router=router)
    return {"pages": pages, "issues": report.issues}


def assemble(state: MigrationState) -> dict:
    """Write the .pbip project (TMDL semantic model + PBIR report) to disk."""

    assert state.model is not None
    path = assemble_pbip(state.model, state.out_dir, state.pages)
    return {"pbip_path": str(path)}


def validate_tmdl(state: MigrationState) -> dict:
    """Load the written semantic model with Microsoft's TMDL serializer (TOM) and report problems:
    invalid TMDL, and inconsistent metadata such as duplicate tables or relationships to missing
    columns. The model's only structural check; the CLI won't run without the tool."""

    assert state.pbip_path is not None
    report = MigrationReport()
    result = tmdl_cli.run_tmdl_validation(tmdl_cli.definition_dir(state.pbip_path))
    if result is None:
        report.add(
            IssueSeverity.WARNING,
            "tmdl",
            "validator",
            "The semantic model wasn't validated: tmdl-validate didn't run (build tools/tmdl-validate; "
            "needs .NET).",
        )
        return {"issues": report.issues}

    findings = list(tmdl_cli.iter_findings(result))
    for severity, where, message in findings:
        report.add(severity, "tmdl", where, message)
    report.add(
        IssueSeverity.INFO,
        "tmdl",
        "validator",
        f"TMDL validation: {result.get('result', 'unknown')} ({len(findings)} error(s)).",
    )
    return {"issues": report.issues}


def validate_pbir(state: MigrationState) -> dict:
    """Check the written report: Microsoft's powerbi-report-author validator (schemas, catalog),
    then t2pbi's reference check against the semantic model, which that validator never opens."""

    assert state.pbip_path is not None
    report = MigrationReport()
    for problem in check_report_references(Path(state.pbip_path).parent):
        report.add(IssueSeverity.ERROR, "pbir", "REFERENCE", str(problem))

    result = run_pbir_validation(state.pbip_path)
    if result is None:
        report.add(
            IssueSeverity.WARNING,
            "pbir",
            "validator",
            "The report wasn't validated: powerbi-report-author didn't run (npm ci in tools/).",
        )
        return {"issues": report.issues}

    for severity, code, message in iter_findings(result):
        report.add(severity, "pbir", code, message)

    report.add(
        IssueSeverity.INFO,
        "pbir",
        "validator",
        f"PBIR validation: {result.get('result', 'unknown')} "
        f"({result.get('errorCount', 0)} error(s), {result.get('warningCount', 0)} warning(s)).",
    )
    return {"issues": report.issues}


def open_desktop(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Prove the project opens in Power BI Desktop: open it, load its data, and have the model
    engine check every measure. Every run does this; a project that passes the validators can
    still be one Desktop won't load (a circular dependency, a duplicate name).

    - Desktop refuses the project: a fact about the files. An ERROR says what Desktop said, read
      from its dialog (t2pbi.desktop.refusal), and the "opens in Desktop" check fails; with
      --refine, making it open is the agent's first work item.
    - Desktop can't be used (not signed in, a hang, a crash): a fact about this machine. An ERROR
      says the project isn't verified.
    - The data doesn't load: a WARNING, since a source this machine can't reach does that too.
      A measure the engine finds broken is an ERROR.
    """

    assert state.pbip_path is not None
    report = MigrationReport()
    pbip = Path(state.pbip_path).resolve()
    shown = {"desktop_model": model_fingerprint(pbip.parent), "desktop_report": report_fingerprint(pbip.parent)}
    try:
        pid = bridge.open_report(pbip, evidence_dir=_evidence_dir(state))
    except bridge.ProjectRefused as exc:
        refusal = describe_refusal(exc.title, exc.image, pbip.parent)
        report.add(
            IssueSeverity.ERROR, "desktop", PROJECT,
            f"Power BI Desktop refuses to open the project: {refusal.summary}", detail=_refusal_detail(refusal),
        )
        return {
            "desktop_status": "refused", "desktop_refusal": refusal, "model_facts": {OPENS: refusal.summary},
            **shown, "issues": report.issues,
        }
    except Exception as exc:  # noqa: BLE001 - this machine's Desktop, not the project
        report.add(IssueSeverity.ERROR, "desktop", PROJECT, f"The project wasn't verified in Power BI Desktop: {exc}.")
        if runtime.context.refine:
            report.add(IssueSeverity.WARNING, "refine", "desktop", "Refinement skipped: it needs Power BI Desktop.")
        return {"desktop_status": "unavailable", "issues": report.issues}

    refresh_error = None
    try:
        asyncio.run(load_data(pid))
    except Exception as exc:  # noqa: BLE001 - recorded as what Desktop found
        refresh_error = engine_message(str(exc))
    engine, note = _engine_facts(pid, pbip.parent, refresh_error)
    for key, detail in engine.items():
        if key == REFRESH_FAILED:
            report.add(
                IssueSeverity.WARNING, "desktop", "data",
                f"The data didn't load in Power BI Desktop: {refresh_error}. A source this machine can't "
                "reach (a server, a file elsewhere) does this too.",
            )
        else:
            what = key.split("::", 1)[-1].removeprefix(ENGINE_CHECK)
            report.add(IssueSeverity.ERROR, "desktop", what, f"The model engine finds it broken: {detail}")
    if note:
        report.add(IssueSeverity.INFO, "desktop", "engine", note)
    report.add(
        IssueSeverity.INFO, "desktop", PROJECT,
        f"Opened in Power BI Desktop (pid {pid}){', data loaded' if refresh_error is None else ''}.",
    )
    return {"desktop_status": "open", "desktop_pid": pid, "model_facts": engine, **shown, "issues": report.issues}


def close_desktop(state: MigrationState) -> dict:
    """Close the Desktop this run opened, when no refinement follows."""

    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    return {"desktop_pid": None}


def prepare_workspace(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Turn the written project into a git repository with the first pass as its baseline commit,
    so every refinement is a reviewable, reversible commit on top; and match the user's Tableau
    screenshots to the pages, for the visual judge."""

    assert state.pbip_path is not None
    baseline = Workspace(state.pbip_path).init()
    report = MigrationReport()
    report.add(
        IssueSeverity.INFO, "refine", "workspace",
        f"Project is a git repository; first-pass baseline is commit {baseline}.",
    )
    pages = [p.display_name for p in read_project(Path(state.pbip_path).parent).pages]
    references = _screenshots(state, runtime.context.reference_images, pages, report)
    if references:
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            f"{len(references)} of {len(pages)} page(s) have Tableau screenshots to be compared with.",
            detail="Not compared: " + ", ".join(p for p in pages if p not in references)
            if len(references) < len(pages) else None,
        )
    return {"refine_baseline": baseline, "references": references, "issues": report.issues}


def _desktop_probe(state: MigrationState, tries: int) -> Callable[[], str]:
    """The agent's way to see whether its change makes Desktop open the project (about 40 s a
    try): open it as it is now, then close it. ``tries`` per agent run."""

    assert state.pbip_path is not None
    pbip = Path(state.pbip_path).resolve()
    evidence = _evidence_dir(state)
    left = [tries]

    def probe() -> str:
        if left[0] <= 0:
            return "No tries left in this run. Finish: the review opens the project itself."
        left[0] -= 1
        more = f"({left[0]} {'try' if left[0] == 1 else 'tries'} left)"
        try:
            pid = bridge.open_report(pbip, evidence_dir=evidence)
        except bridge.ProjectRefused as exc:
            return f"Desktop still refuses it: {describe_refusal(exc.title, exc.image, pbip.parent).summary} {more}"
        except Exception as exc:  # noqa: BLE001 - reported to the agent; the review decides
            return f"Desktop didn't open it ({exc}); that may be this machine rather than the change. {more}"
        bridge.close(pid)
        return f"Desktop opens the project now. {more}"

    return probe


def _evidence_dir(state: MigrationState) -> Path:
    """Where Desktop's evidence is kept (the image of a refusal dialog): beside the project, never
    in the files git tracks."""

    return Path(state.out_dir) / ".desktop"


def _refusal_detail(refusal: DesktopRefusal) -> str | None:
    parts = []
    if refusal.objects:
        parts.append("It names: " + ", ".join(refusal.objects) + ".")
    if refusal.image:
        parts.append(f"Image of Desktop's dialog: {refusal.image}")
    return " ".join(parts) or None


def _screenshots(state: MigrationState, folder: str | None, pages: list[str], report: MigrationReport) -> dict:
    """The user's Tableau screenshots per page (page name -> image paths), with a report line for
    each one that can't be used."""

    assert state.workbook is not None
    if not folder:
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            "No Tableau screenshots given (--reference-images DIR), so no page is compared with a picture.",
        )
        return {}
    if not Path(folder).is_dir():
        report.add(IssueSeverity.WARNING, "refine", "desktop", f"The screenshots folder {folder} doesn't exist.")
        return {}
    sheets = [ws.name for ws in state.workbook.worksheets] + [d.name for d in state.workbook.dashboards]
    shots = match_screenshots(folder, sheets)
    # Only pages are judged. A sheet hidden in Tableau has none (it's a visual on a dashboard), so
    # its screenshots are left out, but not reported as misnamed.
    no_page = [s for s in shots.images if s not in pages]
    if no_page:
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            f"Screenshots of sheets without a page of their own, not judged: {', '.join(no_page)}.",
        )
    shots.images = {s: paths for s, paths in shots.images.items() if s in pages}
    for sheet, folders in shots.ambiguous.items():
        report.add(
            IssueSeverity.WARNING, "refine", sheet,
            f"Not compared with a picture: several screenshot folders match it ({', '.join(folders)}).",
        )
    if shots.unmatched:
        report.add(
            IssueSeverity.WARNING, "refine", "desktop",
            f"Screenshot folders named after no sheet, not used: {', '.join(shots.unmatched)}.",
        )
    if shots.loose:
        report.add(
            IssueSeverity.WARNING, "refine", "desktop",
            f"Screenshots outside a sheet's folder, not used: {', '.join(shots.loose)} "
            "(put each sheet's images in a folder named after the sheet).",
        )
    if not shots.images:
        report.add(
            IssueSeverity.WARNING, "refine", "desktop",
            "No page has screenshots (one folder per sheet, named after it), so none is compared with a picture.",
        )
    return {sheet: [str(p) for p in paths] for sheet, paths in shots.images.items()}


def sync_desktop(state: MigrationState) -> dict:
    """Reopen Power BI Desktop on the project as it is on disk. Desktop reloads the report from
    disk but never the model, so after the agent changed the model (before the review), after a
    change was reverted, or when a reload failed, the review's evidence would describe a project
    that isn't there. What Desktop finds is evidence, not a reason to stop:

    - it refuses the files: the "opens in Desktop" check fails, and the review refuses the change;
    - it fails another way while a change awaits its review: counted against the change too (the
      last kept files opened), with the error as the reason;
    - it fails another way on the last kept files: Desktop is unavailable, and refinement stops
      there, since nothing more can be verified;
    - its data refresh fails: a model error the review weighs.
    """

    assert state.pbip_path is not None
    report = MigrationReport()
    pbip = Path(state.pbip_path).resolve()
    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    shown = {"desktop_model": model_fingerprint(pbip.parent), "desktop_report": report_fingerprint(pbip.parent)}
    candidate = state.current_item is not None
    try:
        pid = bridge.open_report(pbip, evidence_dir=_evidence_dir(state))
    except bridge.ProjectRefused as exc:
        refusal = describe_refusal(exc.title, exc.image, pbip.parent)
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            f"Power BI Desktop refuses the project as it is now: {refusal.summary}", detail=_refusal_detail(refusal),
        )
        return {"desktop_status": "refused", "desktop_pid": None, "desktop_refusal": refusal,
                "model_facts": {OPENS: refusal.summary}, **shown, "issues": report.issues}
    except Exception as exc:  # noqa: BLE001 - weighed against the change, or the end of refinement
        if candidate:
            refusal = DesktopRefusal(title="(no dialog)", text=f"Power BI Desktop didn't open it: {exc}")
            report.add(IssueSeverity.INFO, "refine", "desktop", f"{refusal.summary}; the change under review is suspected.")
            return {"desktop_status": "refused", "desktop_pid": None, "desktop_refusal": refusal,
                    "model_facts": {OPENS: refusal.summary}, **shown, "issues": report.issues}
        report.add(
            IssueSeverity.WARNING, "refine", "desktop",
            f"Refinement stopped: Power BI Desktop no longer opens the last kept version of the project ({exc}), "
            "so no more changes can be verified. The project stays at its last kept commit.",
        )
        return {"desktop_status": "unavailable", "desktop_pid": None, "issues": report.issues}
    refresh_error = None
    try:
        asyncio.run(load_data(pid))
    except Exception as exc:  # noqa: BLE001 - recorded as a failure the review weighs
        refresh_error = engine_message(str(exc))
    engine, note = _engine_facts(pid, pbip.parent, refresh_error)
    if note:  # the engine couldn't be asked: its earlier findings stand
        engine = {k: v for k, v in state.model_facts.items() if k not in (REFRESH_FAILED, OPENS)} | engine
        report.add(IssueSeverity.INFO, "refine", "desktop", note)
    report.add(
        IssueSeverity.INFO, "refine", "desktop",
        f"Reopened in Power BI Desktop (pid {pid}) on the project as it is now"
        + (f"; its data didn't load: {refresh_error}." if refresh_error else ", data loaded."),
    )
    return {"desktop_status": "open", "desktop_pid": pid, "desktop_refusal": None, "model_facts": engine,
            **shown, "issues": report.issues}


def assess(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Build the work list: what's wrong with each page, from checks derived from the workbook,
    problems already in the report, Desktop's engine and the visual judge. No hand-written
    expectations are needed. While Desktop refuses the project, the project is the only item:
    there is no evidence about the pages until it opens, and then this runs again."""

    assert state.workbook is not None and state.pbip_path is not None
    project = read_project(Path(state.pbip_path).parent)
    expected = derive_expectations(state.workbook, Path(state.input_path).name)
    results = score_structural(expected, project)
    report = MigrationReport()
    # How many were failing when refinement began: measured once, not again after the project
    # was made to open.
    at_start = state.failing_at_start if state.refine_picks else None

    if state.desktop_status == "refused":
        failing = {**failures(results), **validator_failures(state.pbip_path), **state.model_facts}
        why = state.desktop_refusal.summary if state.desktop_refusal else "Power BI Desktop refuses to open it"
        report.add(
            IssueSeverity.INFO, "refine", PROJECT,
            "To refine first: Power BI Desktop refuses the project. The pages are assessed once it opens.",
            detail=why,
        )
        return {
            "work_items": [project_item(why)],
            "failing_checks": failing,
            "failing_at_start": at_start if at_start is not None else len(failing),
            "page_scores": {},
            "issues": report.issues,
        }

    scores: dict[str, int] = {}
    mismatches: dict[str, list[tuple[str, str]]] = {}
    data: dict[str, str] = {}
    if state.desktop_pid is not None:
        data, note = _data_facts(state.desktop_pid, project)
        if note:
            report.add(IssueSeverity.INFO, "refine", "data", note)
    chat = runtime.context.chat_model
    if state.desktop_pid is not None and chat is not None:
        sheets = {sheet.name: sheet for sheet in expected.sheets}
        work = pictures.work_dir(state.out_dir)
        for page in project.pages:
            references = [Path(p) for p in state.references.get(page.display_name, [])]
            sheet = sheets.get(page.display_name)
            if not references or sheet is None:
                continue
            judged = pictures.judge_page(
                chat, state.desktop_pid, page.name, sheet, references, pictures.shot_path(work, page.name),
                _facts_on(data, page.display_name),
            )
            if judged.score is None:
                report.add(IssueSeverity.INFO, "refine", page.display_name, f"Not judged: {judged.error}.")
                continue
            scores[page.display_name] = judged.score
            mismatches[page.display_name] = judged.mismatches
            report.add(
                IssueSeverity.INFO, "refine", page.display_name, f"Judge: {judged.score}/10 against Tableau.",
                detail="; ".join(f"{c}: {note}" for c, note in judged.mismatches) or None,
            )

    errors = validator_failures(state.pbip_path)
    items = build_work_list(results, state.issues, project, mismatches, errors, data)
    failing = {**failures(results), **errors, **data, **state.model_facts}
    if not items:
        report.add(
            IssueSeverity.INFO, "refine", "work list",
            "Nothing to refine: every derived check passes, the validators report no errors and "
            "every visual has data.",
        )
    for item in items:
        report.add(
            IssueSeverity.INFO, "refine", item.page,
            f"To refine: {len(item.problems)} problem(s).",
            detail="; ".join(f"{p.check}: {p.detail}" for p in item.problems),
        )
    return {
        "work_items": items,
        "failing_checks": failing,
        "failing_at_start": at_start if at_start is not None else len(failing),
        "page_scores": scores,
        "issues": report.issues,
    }


def pick_item(state: MigrationState) -> dict:
    """Take the next page off the work list (a refused page comes back first, for its retry)."""

    item, rest = state.work_items[0], state.work_items[1:]
    return {
        "current_item": item,
        "work_items": rest,
        "refine_picks": state.refine_picks + 1,
        "agent_summary": "",
        "agent_error": None,
    }


def fix_item(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Run the refinement agent on one work item: a page, or the project while Desktop refuses it.
    It edits the report's PBIR files directly and the model's measures and calculated columns one
    at a time, each save validated; the review decides whether the change is kept."""

    item = state.current_item
    assert item is not None and state.workbook is not None and state.pbip_path is not None
    workbook, pbip_path = state.workbook, state.pbip_path
    project_dir = Path(pbip_path).parent
    files = ReportFiles(project_dir)
    model = ModelFiles(project_dir)
    workbook_file = Path(state.input_path).name

    def check_page() -> str:
        now = {**derived_failures(workbook, workbook_file, project_dir), **validator_failures(pbip_path)}
        mine = [f"- {k.split('::', 1)[1]}: {v}" for k, v in now.items() if k.startswith(f"{item.page}::")]
        broke = [f"- {k}: {v}" for k, v in now.items() if k not in state.failing_checks]
        lines = ["Still failing on this page (checks and validator errors):", *(mine or ["- nothing"])]
        if broke:
            lines += ["Newly failing (the review will refuse the change until these pass again):", *broke]
        if item.page in state.page_scores:
            lines.append("The picture is judged against Tableau after you finish.")
        if item.kind == "project":
            lines.append("Whether Desktop opens the project: call open_in_desktop.")
        return "\n".join(lines)

    if item.kind == "project":
        brief = build_project_brief(item, state.desktop_refusal, model)
    else:
        try:
            current: dict[str, Any] = files.overview(item.page)
        except ReportFileError as exc:
            current = {"error": str(exc)}
        references = state.references.get(item.page, [])
        images = [
            (f"Image: the Tableau original{f' (view {n} of {len(references)})' if len(references) > 1 else ''}.", Path(p))
            for n, p in enumerate(references, 1)
        ]
        page_id = _page_id(read_project(project_dir), item.page)
        shot = pictures.shot_path(pictures.work_dir(state.out_dir), page_id) if page_id else None
        if shot is not None and shot.is_file():
            images.append(("Image: the Power BI page now.", shot))
        brief = build_brief(item, tableau_facts(workbook, item.page), current, images)

    workspace = Workspace(pbip_path)
    pid = state.desktop_pid

    def model_errors() -> tuple[list[str], str | None]:
        """After a model save: the TMDL validator, the report's references to the model and, with
        Desktop open, the engine on the measures and columns changed since the last commit."""

        tmdl = tmdl_cli.run_tmdl_validation(tmdl_cli.definition_dir(pbip_path))
        errors = [f"TMDL {where}: {message}" for severity, where, message in tmdl_cli.iter_findings(tmdl or {})
                  if severity is IssueSeverity.ERROR]
        errors += report_errors(pbip_path)
        if pid is None:
            return errors, "No Power BI Desktop is open, so the DAX wasn't checked by the model engine."
        try:
            errors += [f"DAX {e}" for e in asyncio.run(check_model_dax(pid, model.pending_definitions(workspace.committed)))]
        except Exception as exc:  # noqa: BLE001 - an unreachable engine leaves the other checks
            return errors, f"The model engine couldn't check the DAX ({exc})."
        return errors, None

    context = runtime.context
    probe = _desktop_probe(state, context.max_desktop_probes) if item.kind == "project" else None
    tools = make_tools(files, item.page, lambda: report_errors(pbip_path), check_page, model, model_errors, probe)
    run = run_agent(context.chat_model, tools, brief, context.max_agent_steps)
    report = MigrationReport()
    if run.error:
        report.add(IssueSeverity.WARNING, "refine", item.page, f"Agent run ended early: {run.error}.")
    else:
        report.add(IssueSeverity.INFO, "refine", item.page, f"Agent ({run.tool_calls} tool call(s)): {run.summary}")
    return {"agent_summary": run.summary, "agent_error": run.error, "issues": report.issues}


def review_item(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """The gate: keep the agent's change as a commit, or revert it (and give the page one retry,
    with the reasons). Nothing the agent does can influence the checks used here."""

    item = state.current_item
    assert item is not None and state.workbook is not None and state.pbip_path is not None
    workspace = Workspace(state.pbip_path)
    project_dir = Path(state.pbip_path).parent
    report = MigrationReport()
    summary = state.agent_summary or (f"partial change, agent stopped: {state.agent_error}" if state.agent_error else "")

    if not workspace.diff().strip():
        outcome = RefineOutcome(page=item.page, outcome="failed" if state.agent_error else "unchanged", summary=summary)
        report.add(IssueSeverity.INFO, "refine", item.page, f"No change made: {summary or 'no reason given'}.")
        return {"current_item": None, "refine_log": [*state.refine_log, outcome], "issues": report.issues}

    # Never a verdict without a Desktop given these files. A changed model was reopened already
    # (sync_desktop); a changed report is reloaded. A reload that fails (Desktop stuck "loading
    # project" once) or no Desktop open sends the change to sync_desktop first, and back here.
    report_now = report_fingerprint(project_dir)
    desktop: dict[str, Any] = {}
    if report_now != state.desktop_report:
        if state.desktop_status != "open" or state.desktop_pid is None:
            return {"desktop_model": None}
        try:
            bridge.reload(state.desktop_pid)
        except bridge.BridgeError as exc:
            report.add(
                IssueSeverity.WARNING, "refine", item.page,
                f"Desktop didn't reload the change ({exc}); it is reopened on the files before the review.",
            )
            return {"desktop_model": None, "issues": report.issues}
        desktop = {"desktop_report": report_now}

    project = read_project(project_dir)
    # A model change can reach every page (a measure the dashboard uses too), and Desktop was
    # reopened on it (sync_desktop) with its findings; a report change reaches its page. What
    # Desktop found (model_facts) is current: measured on these files.
    model_changed = workspace.changed(workspace.model_folder)
    data_before = {k: v for k, v in state.failing_checks.items() if _is_data_key(k)}
    data_after = dict(data_before)
    opened = state.desktop_status == "open" and state.desktop_pid is not None
    if opened and item.kind == "page":  # the project item's pages are assessed afresh once it opens
        pages = None if model_changed else [item.page]
        found, note = _data_facts(state.desktop_pid, project, pages)
        if note:
            report.add(IssueSeverity.INFO, "refine", item.page, f"{note}; the data facts are left as they were.")
        else:
            data_after = {k: v for k, v in data_before.items()
                          if pages is not None and not k.startswith(f"{item.page}::")} | found
    after = {
        **derived_failures(state.workbook, Path(state.input_path).name, project_dir),
        **validator_failures(state.pbip_path),
        **data_after,
        **state.model_facts,
    }
    page_id = _page_id(project, item.page)
    work = pictures.work_dir(state.out_dir)
    score_before, score_after = state.page_scores.get(item.page), None
    chat = runtime.context.chat_model
    if opened and score_before is not None and page_id and chat is not None:
        sheet = SheetExpectation(name=item.page, kind=_page_kind(state, item.page))
        judged = pictures.judge_page(
            chat, state.desktop_pid, page_id, sheet, [Path(p) for p in state.references[item.page]],
            pictures.shot_path(work, page_id, candidate=True), _facts_on(data_after, item.page),
        )
        score_after = judged.score
        if judged.error:
            report.add(IssueSeverity.INFO, "refine", item.page, f"Change not judged: {judged.error}.")

    gate = after
    if item.kind == "project":
        # Desktop never had the project open before: what its engine finds now couldn't fail
        # before, so it doesn't count as newly failing. The pages are assessed afresh next.
        gate = {k: v for k, v in after.items() if k in state.failing_checks or not is_engine_key(k)}
    verdict = judge_verdict(item, state.failing_checks, gate, score_before, score_after)
    if verdict.accepted:
        commit = workspace.commit(_commit_message(item.page, summary, verdict.reasons))
        if page_id:
            pictures.keep_candidate(work, page_id)
        scores = dict(state.page_scores)
        if score_after is not None:
            scores[item.page] = score_after
        outcome = RefineOutcome(
            page=item.page, outcome="accepted", commit=commit, summary=summary, reasons=verdict.reasons
        )
        report.add(
            IssueSeverity.INFO, "refine", item.page, f"Kept as commit {commit}: {summary}",
            detail="; ".join(verdict.reasons),
        )
        return {
            "current_item": None,
            "failing_checks": after,
            "page_scores": scores,
            "refine_log": [*state.refine_log, outcome],
            "issues": report.issues,
            **desktop,
        }

    workspace.revert()
    retry = [item.model_copy(update={"attempts": 1, "feedback": verdict.reasons})] if item.attempts == 0 else []
    outcome = RefineOutcome(page=item.page, outcome="rejected", summary=summary, reasons=verdict.reasons)
    report.add(
        IssueSeverity.INFO, "refine", item.page,
        f"Change refused and reverted{'; retrying once' if retry else ''}: {summary}",
        detail="; ".join(verdict.reasons),
    )
    return {
        "current_item": None,
        "work_items": retry + state.work_items,
        "refine_log": [*state.refine_log, outcome],
        "issues": report.issues,
        **desktop,
    }


def finalize_refine(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Close Desktop and report what refinement did."""

    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    report = MigrationReport()
    kept = [o for o in state.refine_log if o.outcome == "accepted"]
    report.add(
        IssueSeverity.INFO, "refine", "summary",
        f"Refinement kept {len(kept)} of {len(state.refine_log)} agent attempt(s); "
        f"failing checks and validator errors {state.failing_at_start} -> {len(state.failing_checks)}.",
        detail="; ".join(f"{o.page}: {o.outcome}{f' ({o.commit})' if o.commit else ''}" for o in state.refine_log)
        or None,
    )
    if state.work_items:
        report.add(
            IssueSeverity.INFO, "refine", "budget",
            f"Not attempted (budget of {runtime.context.max_refine_items} agent runs): "
            + ", ".join(item.page for item in state.work_items) + ".",
        )
    if state.desktop_status == "refused":
        report.add(
            IssueSeverity.WARNING, "refine", PROJECT,
            "The pages weren't refined: Power BI Desktop still refuses the project, and the pages are "
            "assessed only once it opens.",
        )
    return {"desktop_pid": None, "issues": report.issues}


def _commit_message(page: str, summary: str, reasons: list[str]) -> str:
    """Subject ``Refine <page>: <summary>``, cut at a word to fit git's 72 characters (the whole
    summary then opens the body); the review's reasons follow in the body."""

    subject = f"Refine {page}: {summary or 'agent change'}"
    body = list(reasons)
    if len(subject) > 72:
        subject = subject[:71].rsplit(" ", 1)[0] + "…"
        body.insert(0, summary)
    return subject + "\n\n" + "\n".join(body)


def _data_facts(pid: int, project: Project, pages: list[str] | None = None) -> tuple[dict[str, str], str | None]:
    """Visuals with no data, from Desktop's model engine: ``{"<page>::data: ...": detail}``, and
    why they couldn't be checked (then empty)."""

    try:
        found = asyncio.run(query_data_facts(pid, project, pages))
    except Exception as exc:  # noqa: BLE001 - unchecked data degrades to the other checks
        return {}, f"Data not checked: the model engine couldn't be queried ({exc})"
    return {fact.key: fact.detail for fact in found}, None


def _engine_facts(pid: int, project_dir: Path, refresh_error: str | None = None) -> tuple[dict[str, str], str | None]:
    """What Desktop's model engine finds wrong with the model it loaded (broken measures, a failed
    refresh), keyed as model validator errors; and why the measures couldn't be checked."""

    measures = {name: table for name, (table, _) in read_project(project_dir).measures.items()}
    try:
        broken = asyncio.run(broken_measures(pid, measures))
    except Exception as exc:  # noqa: BLE001 - unchecked measures degrade to the other checks
        return engine_failures({}, refresh_error), f"Measures not checked: the model engine couldn't be queried ({exc})"
    return engine_failures(broken, refresh_error), None


def _desktop_stale(state: MigrationState) -> bool:
    """Desktop must be reopened on the files: it was given another model (it reloads a report,
    never a model), or it refused a report other than the one on disk. A report change on an open
    Desktop needs only a reload, which the review does. Never once Desktop is unavailable."""

    if state.pbip_path is None or state.desktop_status in (None, "unavailable"):
        return False
    project_dir = Path(state.pbip_path).parent
    if model_fingerprint(project_dir) != state.desktop_model:
        return True
    return state.desktop_status == "refused" and report_fingerprint(project_dir) != state.desktop_report


def _is_data_key(key: str) -> bool:
    return key.split("::", 1)[-1].startswith(DATA_CHECK)


def _facts_on(data: dict[str, str], page: str) -> list[str]:
    return [detail for key, detail in data.items() if key.startswith(f"{page}::")]


def _page_id(project: Project, display_name: str) -> str | None:
    return next((page.name for page in project.pages if page.display_name == display_name), None)


def _page_kind(state: MigrationState, page: str) -> str:
    assert state.workbook is not None
    if any(d.name == page for d in state.workbook.dashboards):
        return "dashboard"
    tooltip_sheets = {name for ws in state.workbook.worksheets for name in ws.tooltip_sheets}
    return "tooltip" if page in tooltip_sheets else "worksheet"


# --------------------------------------------------------------------------------------------
# Routers
# --------------------------------------------------------------------------------------------

ExpressionRoute = Literal["translate", "nothing_to_translate"]
RepairRoute = Literal["repair", "done"]
OutputValidationRoute = Literal["validate", "skip"]
RefineRoute = Literal["refine", "done"]
DataRoute = Literal["packaged_data", "source_connections"]
DesktopRoute = Literal["desktop", "skip"]
WorkRoute = Literal["work", "done"]
FixRoute = Literal["sync", "review"]
ReviewRoute = Literal["sync", "reassess", "work", "done"]
SyncRoute = Literal["review", "work", "done"]


def route_expressions(
    state: MigrationState, runtime: Runtime[MigrationContext]
) -> ExpressionRoute:
    """After model mapping: translate the calculated fields with the LLM, or move on."""

    return "translate" if state.pending_expressions else "nothing_to_translate"


def route_after_expression_validation(state: MigrationState) -> RepairRoute:
    """Loop back for a repair pass while any field is still pending (validation clears the
    pending set once the attempt budget is spent, so this always terminates)."""

    return "repair" if state.pending_expressions else "done"


def route_output_validation(
    state: MigrationState, runtime: Runtime[MigrationContext]
) -> OutputValidationRoute:
    """After assembly: run the validators (TMDL, then PBIR). Always, from the CLI; ``skip`` is for
    tests and offline scoring only."""

    return "validate" if runtime.context.run_output_validation else "skip"


def route_packaged_data(state: MigrationState, runtime: Runtime[MigrationContext]) -> DataRoute:
    """After ingest: load a .twbx's packaged data (unpack its extracts) only when the run asks
    for it; otherwise the model keeps the workbook's own connections."""

    return "packaged_data" if runtime.context.use_packaged_data else "source_connections"


def route_desktop(state: MigrationState, runtime: Runtime[MigrationContext]) -> DesktopRoute:
    """After validation: prove the project opens in Power BI Desktop. Always, from the CLI;
    ``skip`` is for tests and offline scoring only."""

    return "desktop" if runtime.context.use_desktop else "skip"


def route_refine(state: MigrationState, runtime: Runtime[MigrationContext]) -> RefineRoute:
    """After Desktop opened the project: refine when the run asks for it. A project Desktop
    refuses is refined too (making it open is the first work item); not when Desktop couldn't be
    used, since refinement needs its evidence."""

    return "refine" if runtime.context.refine and state.desktop_status in ("open", "refused") else "done"


def route_work(state: MigrationState, runtime: Runtime[MigrationContext]) -> WorkRoute:
    """After assessing or reviewing: the next page, while there's work, agent runs are left and
    Desktop can still verify a change."""

    if state.desktop_status == "unavailable":
        return "done"
    if state.work_items and state.refine_picks < runtime.context.max_refine_items:
        return "work"
    return "done"


def route_after_fix(state: MigrationState) -> FixRoute:
    """After the agent's turn: reopen Desktop first if the agent changed the model (or Desktop
    refused the files it had), so the review sees the project it's judging."""

    return "sync" if _desktop_stale(state) else "review"


def route_after_review(state: MigrationState, runtime: Runtime[MigrationContext]) -> ReviewRoute:
    """After the review: reopen Desktop when it isn't showing the files (a refused model change
    was reverted, a change was refused by Desktop, a reload failed and the change still awaits
    its review); assess the pages once a change made the project open; otherwise on to the next
    item, or done."""

    if state.desktop_status == "unavailable":
        return "done"
    if _desktop_stale(state):
        return "sync"
    last = state.refine_log[-1] if state.refine_log else None
    if state.current_item is None and last is not None and last.page == PROJECT and last.outcome == "accepted":
        return "reassess"  # the project opens now: measure the pages with Desktop's evidence
    return route_work(state, runtime)


def route_after_sync(state: MigrationState, runtime: Runtime[MigrationContext]) -> SyncRoute:
    """After reopening Desktop: the review that was waiting for it, or the next page, or done
    (also when Desktop no longer opens the last kept files: nothing more can be verified)."""

    return "review" if state.current_item is not None else route_work(state, runtime)
