"""Graph nodes and routers.

Nodes are thin: each reads the state, delegates the real work to the ingest / parse / mapping /
validate / emit layers, and returns a partial state update. Issues a node finds are returned in
``issues`` (appended by the state's reducer), never written anywhere else.

Routers decide which edge to follow. They read the state and the run context and return a route
label; the labels are mapped to nodes in :mod:`t2pbi.graph.pipeline`.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from langgraph.runtime import Runtime

from t2pbi import control
from t2pbi.desktop import bridge
from t2pbi.desktop.look import PageLooker, page_fingerprint
from t2pbi.desktop.refusal import DesktopRefusal, describe_refusal
from t2pbi.desktop.session import (
    PageCapturer,
    broken_measures,
    check_model_dax,
    load_data,
    query_visual_data,
)
from t2pbi.emit import assemble_pbip
from t2pbi.fidelity import read_project, score_structural
from t2pbi.fidelity.data import count_key
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.fidelity.project import Page, Project
from t2pbi.fidelity.references import match_screenshots
from t2pbi.graph.state import MigrationContext, MigrationState, Pause
from t2pbi.ingest import data_files, extracts, load_workbook
from t2pbi.ir.powerbi_ir import PBIMeasure
from t2pbi.ir.tableau_ir import strip_brackets
from t2pbi.llm.events import report_progress, report_unusable
from t2pbi.mapping import expression_translator, model_mapper, visual_mapper
from t2pbi.mapping.report import IssueSeverity, MigrationReport
from t2pbi.mapping.visual_router_llm import LLMVisualRouter
from t2pbi.parse import parse_workbook
from t2pbi.refine import pictures
from t2pbi.refine.agent import (
    build_round_brief,
    make_tools,
    project_evidence,
    round_report,
    run_agent,
)
from t2pbi.refine.facts import tableau_facts
from t2pbi.refine.handover import HandoverInputs
from t2pbi.refine.handover import render as render_handover
from t2pbi.refine.judge import (
    JudgeInputs,
    drop_covered,
    inventory,
    judge_all,
    relabel_missing,
    write_judgement,
)
from t2pbi.refine.layout import check_page, check_project, describe, reference_boxes
from t2pbi.refine.layout_agent import MAX_CROPS, LayoutSession, build_layout_brief, run_layout_agent
from t2pbi.refine.ledger import ledger, write_ledger
from t2pbi.refine.model_files import ModelFiles
from t2pbi.refine.problems import (
    JUDGE_CHECK,
    LAYOUT_LEFT_CHECK,
    PROJECT,
    Problem,
    ProblemSource,
    RoundOutcome,
    final_round,
    findings,
    judge_problems,
    layout_problems,
    object_name,
    rank,
    retryable,
)
from t2pbi.refine.problems import reconcile as reconcile_problems
from t2pbi.refine.report_files import ReportFileError, ReportFiles
from t2pbi.refine.review import (
    ENGINE_CHECK,
    OPENS,
    REFRESH_FAILED,
    derived_failures,
    engine_failures,
    failures,
    report_errors,
    untranslated_failures,
    validator_failures,
)
from t2pbi.refine.workspace import Workspace
from t2pbi.validate import tmdl_cli
from t2pbi.validate.model_engine import engine_message
from t2pbi.validate.pbir_cli import iter_findings, run_pbir_validation
from t2pbi.validate.report_refs import check_report_references

# --------------------------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------------------------


def ingest(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Read the .twb/.twbx and parse it into the Tableau IR, with its data files found on this
    machine (``ingest/data_files.py``: beside the workbook, as Tableau looks for them).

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
    packaged = extracts.packaged_extracts(workbook, state.input_path)
    if packaged and not runtime.context.use_packaged_data:
        report.add(
            IssueSeverity.INFO, "ingest", "extract",
            "The package also carries its data as a Tableau extract. The model keeps the workbook's "
            "own connections (the live source); for a preview with the packaged data instead, run "
            "with --use-packaged-data.",
        )
    # A source whose packaged extract will be unpacked needn't be found: its data comes from there.
    unpacking = packaged if runtime.context.use_packaged_data else {}
    workbook = data_files.locate(workbook, state.input_path, report, skip=unpacking)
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
            report_unusable(f"translator: {calc.display_name}",
                            f"left BLANK() after {state.translation_attempts} attempt(s): {'; '.join(feedback[key])}")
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


def stop_without_llm(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """The LLM stopped answering: record why, as the run's error. The CLI exits 2, as for an LLM
    that isn't configured (the owner's decision, 2026-12-08: fail loudly).

    In the first pass the run ends here, with no project written: a project whose every LLM step
    failed isn't a migration, and each step after would wait out its own time limit to fail the
    same way. In refinement the project is written and opens: it ends on its latest sound round
    (``finalize_refine``)."""

    reason = runtime.context.llm_breaker.reason or "it stopped answering"
    then = ("Refinement stopped; the project ends on its latest round that opens and validates."
            if state.pbip_path is not None
            else "The run stopped before writing the project.")
    report = MigrationReport()
    report.add(IssueSeverity.ERROR, "llm", "LLM", f"The LLM (Azure OpenAI) isn't answering: {reason}. {then}")
    return {"llm_stopped": reason, "issues": report.issues}


def pause(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Pause the run: its budget is spent, or the LLM stopped answering (the owner's decisions,
    2026-12-14), or the user asked for a pause (``t2pbi.control``, from the supervisor UI:
    2026-12-15). Everything done so far is saved (the checkpointer saved the state after the last
    step; the project's files are as that step left them), Desktop is closed, and the run waits
    for the user, with what it has cost so far.

    It picks up where it stopped, or ends, as the user decides (``interrupt``; resumed with
    ``t2pbi resume``): ``{"action": "continue", "add_budget": 3.0}`` or ``{"action": "finish"}``.
    Where that is follows from the state (see :func:`_pause_points`):

    - in the first pass, before a translate pass: translate again, or leave the fields still
      pending ``BLANK()`` and go on mapping visuals;
    - while mapping visuals (the LLM lost): map them again, or write the project as it is;
    - before refinement starts: reopen Desktop and refine, or close it and end;
    - before a round: the next round (it reopens Desktop itself), or end on the latest sound round;
    - after the layout stage (the LLM lost): reopen Desktop and go on, or end.

    Runs again from the start when resumed (LangGraph's rule): what comes before ``interrupt``
    must give the same answer twice. So a pause request is cleared only once the user has
    answered.
    """

    from langgraph.types import interrupt

    context = runtime.context
    meter = context.budget_meter
    if context.llm_breaker.reason is not None:
        reason, detail = "llm_lost", f"The LLM stopped answering: {context.llm_breaker.reason}."
    elif meter is not None and meter.exceeded:
        reason, detail = "budget", f"The run has spent its budget ({meter.spent:.2f} of {meter.budget:.2f} {meter.currency})."
    elif control.pause_requested(state.out_dir):
        reason, detail = "asked", "Paused at your request."
    else:  # resumed in a new process after the LLM stopped answering: its breaker is a new one
        reason, detail = "llm_lost", "The LLM stopped answering."
    resume_to, finish_to = _pause_points(state)
    paused = Pause(reason=reason, detail=detail, resume_to=resume_to, finish_to=finish_to, round=state.round,
                   spent=meter.spent if meter else None, budget=meter.budget if meter else None)
    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)  # a resumed run reopens it on its way back in
    answer = interrupt({
        **paused.model_dump(),
        "spending": meter.report() if meter else None,
        "summary": meter.describe() if meter else None,
    })

    answer = answer if isinstance(answer, dict) else {}
    control.clear_pause_request(state.out_dir)  # answered: a request made before it is spent
    report = MigrationReport()
    update: dict = {"desktop_pid": None}
    if answer.get("action") == "finish":
        decision = "finish"
        if resume_to == "translate_expressions":  # the fields still pending stay BLANK()
            untranslated = dict(state.untranslated)
            for key, calc in state.pending_expressions.items():
                untranslated[key] = "column" if calc.row_level else "measure"
                report.add(IssueSeverity.ERROR, "expression", calc.display_name,
                           "Not translated: the run was told to finish when it paused; left as BLANK().")
            update |= {"pending_expressions": {}, "untranslated": untranslated, "dax_feedback": {}}
    else:
        added = answer.get("add_budget")
        decision = "continue"
        if added and meter is not None:
            meter.add(float(added))
            decision = f"continue, +{float(added):.2f} {meter.currency}"
        context.llm_breaker.reset()
    paused = paused.model_copy(update={"decision": decision})
    then = finish_to if decision == "finish" else resume_to
    report.add(IssueSeverity.INFO, "pause", "run", f"Paused ({reason}): {detail} Decided: {decision}; the run goes on with {then}.")
    return {**update, "pause": paused, "pauses": [*state.pauses, paused], "issues": report.issues}


def _pause_points(state: MigrationState) -> tuple[str, str]:
    """Where a paused run goes on, and where it ends if told to finish, from how far it got."""

    if state.pbip_path is None:  # the first pass
        if not state.pages:  # before a translate pass
            return ("translate_expressions" if state.pending_expressions else "map_visuals"), "map_visuals"
        return "map_visuals", "assemble"
    if state.refine_baseline is None:  # before refinement starts
        return "open_desktop", "close_desktop"
    if state.rounds and state.rounds[-1].round == state.round:  # a round reconciled: before the next
        return "plan_round", "finalize_refine"
    return "sync_desktop", "finalize_refine"  # the layout stage, before the assessment


def recover(state: MigrationState) -> dict:
    """Recover a run that was cut off mid-step: a crash, a reboot, Ctrl+C (the owner's request,
    2026-12-14). The run was saved after its last finished step, so everything up to it is kept;
    the step that was running is done again, from its start, on a clean footing:

    - Desktop: one this run opened that is still running with its project open is closed (a
      process id alone is never trusted: after a reboot it may be another program's); the run
      forgets it either way.
    - Files: with a workspace (refinement started), the project's files go back to what the last
      finished step left (``files_at``: a commit, or a snapshot of uncommitted work), which undoes
      a half-done step and keeps the finished steps' uncommitted work. Before that, the
      interrupted step rewrites its own output.
    - Where it goes on: the interrupted step; through ``sync_desktop`` (Desktop reopened) when that
      step needs Desktop (the layout stage, the assessment, the judge), through ``open_desktop``
      when it was ``prepare_workspace``.

    The interrupted step's model calls were paid and are done again (``spend.json`` counts both).
    """

    assert state.recover is not None
    report = MigrationReport()
    closed = False
    if state.desktop_pid is not None and state.pbip_path is not None:
        closed = bridge.close_if_showing(state.desktop_pid, state.pbip_path)
    restored = None
    interrupted = state.recover.interrupted
    # extend_refine only adds a commit, and files_at is the end of the run before it: putting it
    # back would undo the edits the user made after the run ended.
    if state.pbip_path is not None and state.files_at is not None and interrupted != "extend_refine":
        workspace = Workspace(state.pbip_path)
        if workspace.exists:
            workspace.restore(state.files_at)
            restored = state.files_at
    if interrupted in ("fix_layout", "assess", "judge_pages") and state.desktop_status == "open":
        resume_to = "sync_desktop"
    elif interrupted == "prepare_workspace" and state.desktop_status in ("open", "refused"):
        resume_to = "open_desktop"
    else:
        resume_to = interrupted
    done = state.recover.model_copy(update={"pending": False, "resume_to": resume_to, "restored": restored,
                                            "closed_desktop": closed})
    report.add(
        IssueSeverity.WARNING, "recover", "run",
        f"Recovered a run cut off in {interrupted}: "
        + (f"the files put back as the last finished step left them ({restored}); " if restored else "")
        + ("its Desktop closed; " if closed else "")
        + f"it goes on with {resume_to}. The step's work before the stop is done again.",
    )
    return {"recover": done, "recoveries": [*state.recoveries, done], "desktop_pid": None, "issues": report.issues}


def extend_refine(state: MigrationState) -> dict:
    """More rounds for a run that had finished (``t2pbi resume --more-rounds N``; the owner's
    request, 2026-12-15). The round limit was raised by whoever resumed it (the run's settings);
    this takes the run back into refinement where it ended:

    - Changes made to the project after the run ended (someone edited it in Desktop) are kept as
      a commit of their own, before the agent's: the next assessment measures them with the rest.
    - A run that ended because the LLM stopped answering gets a fresh attempt.
    - From here the rounds work on the open problems first, then retry the ones set aside
      (``plan_round``, ``route_rounds``); or, when the user picked problems for them, on those
      only, the set-aside ones among them back in the queue with a fresh count.

    Desktop is closed (the run closed it when it ended); the round reopens it after the agent.
    Safe to run again: it only adds a commit, and ``recover`` leaves its files as they are."""

    assert state.extend is not None and state.pbip_path is not None
    report = MigrationReport()
    workspace = Workspace(state.pbip_path)
    kept = None
    if workspace.exists and workspace.diff().strip():
        kept = workspace.commit(f"Changes after round {state.round}, not the agent's")
    picked = set(state.extend.problems)
    # A picked problem set aside goes back in the queue with a fresh count (the owner's decision).
    again = {p.key: p.model_copy(update={"status": "open", "attempts": 0,
                                         "note": f"picked for more rounds (was set aside: {p.note})"})
             for p in state.problems if p.key in picked and p.status == "parked"}
    done = state.extend.model_copy(update={"pending": False, "kept": kept, "retried": list(again)})
    works_on = (f"only on the {len(picked)} problem(s) picked" if picked
                else "the open problems first, then the ones set aside")
    report.add(
        IssueSeverity.INFO, "refine", "run",
        f"Refinement extended after round {state.round}: {done.rounds} more round(s), {works_on}."
        + (f" The changes made after the run ended are kept as commit {kept}." if kept else ""),
    )
    return {"extend": done, "extensions": [*state.extensions, done], "llm_stopped": None, "desktop_pid": None,
            "files_at": kept or state.files_at, "problems": [again.get(p.key, p) for p in state.problems],
            "issues": report.issues}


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
      --refine, it is the first problem refinement works on (S0).
    - Desktop can't be used (not signed in, a hang, a crash): a fact about this machine. An ERROR
      says the project isn't verified.
    - The data doesn't load: a WARNING, since a source this machine can't reach does that too.
      A measure the engine finds broken is an ERROR.
    """

    assert state.pbip_path is not None
    report = MigrationReport()
    pbip = Path(state.pbip_path).resolve()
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
            "issues": report.issues,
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
    return {"desktop_status": "open", "desktop_pid": pid, "model_facts": engine, "issues": report.issues}


def close_desktop(state: MigrationState) -> dict:
    """Close the Desktop this run opened, when no refinement follows."""

    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    return {"desktop_pid": None}


def prepare_workspace(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Turn the written project into a git repository with the first pass as its baseline commit,
    so every refinement is a reviewable, reversible commit on top; match the user's Tableau
    screenshots to the pages, for the visual judge and the layout stage; and record where the
    first pass placed each visual (its Tableau zone), the layout checks' baseline."""

    assert state.pbip_path is not None
    baseline = Workspace(state.pbip_path).init()
    report = MigrationReport()
    report.add(
        IssueSeverity.INFO, "refine", "workspace",
        f"Project is a git repository; first-pass baseline is commit {baseline}.",
    )
    project = read_project(Path(state.pbip_path).parent)
    pages = [p.display_name for p in project.pages]
    references = _screenshots(state, runtime.context.reference_images, pages, report)
    if references:
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            f"{len(references)} of {len(pages)} page(s) have Tableau screenshots to be compared with.",
            detail="Not compared: " + ", ".join(p for p in pages if p not in references)
            if len(references) < len(pages) else None,
        )
    return {"refine_baseline": baseline, "references": references, "layout_reference": reference_boxes(project),
            "files_at": baseline,
            "issues": report.issues}


def _desktop_probe(state: MigrationState, tries: int) -> Callable[[], str]:
    """The agent's way to see whether its change makes Desktop open the project (about 40 s a
    try): open it as it is now, then close it. ``tries`` per round."""

    assert state.pbip_path is not None
    pbip = Path(state.pbip_path).resolve()
    evidence = _evidence_dir(state)
    left = [tries]

    def probe() -> str:
        if left[0] <= 0:
            return "No tries left in this round. Finish: the assessment after the round opens the project itself."
        left[0] -= 1
        more = f"({left[0]} {'try' if left[0] == 1 else 'tries'} left)"
        try:
            pid = bridge.open_report(pbip, evidence_dir=evidence)
        except bridge.ProjectRefused as exc:
            return f"Desktop still refuses it: {describe_refusal(exc.title, exc.image, pbip.parent).summary} {more}"
        except Exception as exc:  # noqa: BLE001 - reported to the agent; the assessment decides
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
    """Reopen Power BI Desktop on the project as it is after a round, for the assessment. Desktop
    reloads a report from disk but never a model, so it is reopened every round, not reloaded.
    What it finds is evidence for the assessment:

    - it refuses the files: the "opens in Desktop" problem (S0), the first of the next round;
    - its data refresh fails, or its engine finds a measure broken: problems of the model;
    - it can't be used any more (a hang, a crash, a sign-in): nothing more can be measured, so
      refinement ends, on the latest round assessed that opens and validates.
    """

    assert state.pbip_path is not None
    report = MigrationReport()
    pbip = Path(state.pbip_path).resolve()
    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    try:
        pid = bridge.open_report(pbip, evidence_dir=_evidence_dir(state))
    except bridge.ProjectRefused as exc:
        refusal = describe_refusal(exc.title, exc.image, pbip.parent)
        report.add(
            IssueSeverity.INFO, "refine", "desktop",
            f"Power BI Desktop refuses the project after round {state.round}: {refusal.summary}",
            detail=_refusal_detail(refusal),
        )
        return {"desktop_status": "refused", "desktop_pid": None, "desktop_refusal": refusal,
                "model_facts": {OPENS: refusal.summary}, "issues": report.issues}
    except Exception as exc:  # noqa: BLE001 - nothing more can be measured: refinement ends
        report.add(
            IssueSeverity.WARNING, "refine", "desktop",
            f"Refinement stopped after round {state.round}: Power BI Desktop couldn't be used ({exc}), so the "
            "round can't be assessed. The project ends on the latest round assessed before it.",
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
        f"Reopened in Power BI Desktop (pid {pid}) after round {state.round}"
        + (f"; its data didn't load: {refresh_error}." if refresh_error else ", data loaded."),
    )
    return {"desktop_status": "open", "desktop_pid": pid, "desktop_refusal": None, "model_facts": engine,
            "desktop_stale": False, "issues": report.issues}


def _layout_listed(problems: list[Problem], page: str, *, left: bool = False) -> list[str]:
    """The page's problems not resolved, one line each, for the layout agent's brief: what it left
    on earlier looks (``left``), else the others, from every source but the layout stage (its
    checks are in the brief as they fail now). It records again what is still so of the first,
    and doesn't record the second again: Book1's extra rounds had it re-file the judge's."""

    lines = []
    for p in problems:
        if p.scope != page or p.status == "resolved":
            continue
        if p.check.startswith(LAYOUT_LEFT_CHECK) == left and (left or p.source is not ProblemSource.LAYOUT):
            status = "set aside" if p.status == "parked" else "open"
            lines.append(f"- S{p.severity} {p.check} ({status}): {p.detail[:300]}")
    return lines


def fix_layout(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """The layout stage (refine.layout_agent, DEVLOG 2026-12-09): on each page due (one with
    Tableau screenshots that changed since the stage last looked at it; every such page the first
    time), one conversation with the layout agent. It looks at the page as Desktop draws it and
    makes every visible visual readable, in Tableau's arrangement, by position, size, stacking and
    formatting; what it can't fix that way it leaves on the problem list.

    Nothing is committed here: the round's commit (``reconcile``) holds the layout too, so what
    the judge looks at again (the pages changed since the last commit) includes the developer's
    changes and the layout's alike. The stage ends with Desktop showing the files as they are (one
    reload); if that fails, Desktop is reopened before the assessment (``desktop_stale``).
    """

    assert state.pbip_path is not None and state.desktop_pid is not None and state.workbook is not None
    context = runtime.context
    pbip_path, workbook = state.pbip_path, state.workbook
    project_dir = Path(pbip_path).parent
    project = read_project(project_dir)
    due = _layout_due(state, project)
    report = MigrationReport()
    counts = dict(state.data_counts)
    _, fresh, note = _data_facts(state.desktop_pid, project, [p.display_name for p in due])
    if note:
        report.add(IssueSeverity.INFO, "refine", "layout", note)
    else:
        queried = {p.display_name for p in due}
        counts = {k: v for k, v in counts.items() if k.split("::", 1)[0] not in queried} | fresh
    reference = dict(state.layout_reference)
    files = ReportFiles(project_dir)
    looker = PageLooker(state.desktop_pid, project_dir, pictures.work_dir(state.out_dir) / "layout" / f"round-{state.round}")
    seen, left, looked = dict(state.layout_seen), {}, []
    for n, page in enumerate(due, 1):
        if context.llm_breaker.reason is not None:
            break
        name = page.display_name
        report_progress(f"layout: page '{name}' ({n} of {len(due)})")

        def checks(name: str = name) -> list:
            current = read_project(project_dir).page(name)
            return check_page(current, counts, reference) if current is not None else []

        failing = checks()
        try:
            first = looker.look(name, list(dict.fromkeys(f.visual for f in failing))[:MAX_CROPS])
        except bridge.BridgeError as exc:
            report.add(IssueSeverity.INFO, "refine", name, f"Layout not looked at: Desktop couldn't draw the page ({exc}).")
            continue
        first.number = 1
        session = LayoutSession(page=name, files=files, look_at=looker.look, validate=lambda: report_errors(pbip_path),
                                checks=checks, max_looks=context.max_layout_looks, looks=1)
        brief = build_layout_brief(
            name, size=(page.width, page.height, page.display_option), purpose=state.intents.get(name),
            tableau=tableau_facts(workbook, name), visuals=_layout_lines(page, counts, reference), failing=failing,
            references=[Path(r) for r in state.references.get(name, [])], first_look=first,
            look_labels={v.name: f"{describe(v)} ({v.name})" for v in page.visuals},
            earlier=_layout_listed(state.problems, name, left=True), listed=_layout_listed(state.problems, name),
        )
        run = run_layout_agent(context.chat_model, session, brief, context.max_layout_steps)
        seen[name] = page_fingerprint(project_dir, page.name)
        cost = f"{run.model_calls} model call(s), {run.looks} look(s), {run.saves} save(s), {run.usage}"
        if run.error:
            # Its leftovers so far aren't the page's: it wasn't looked at to the end.
            report.add(IssueSeverity.WARNING, "refine", name, f"Layout agent's run ended early: {run.error} ({cost}).")
            report_unusable(f"layout agent: {name}", f"its run ended early: {run.error}")
            continue
        looked.append(name)
        left |= run.left
        report.add(
            IssueSeverity.INFO, "refine", name, f"Layout agent ({cost}): {run.summary or 'no summary'}",
            detail="; ".join(f"left {key.split('::', 1)[1]}: {why}" for key, (_, why) in run.left.items()) or None,
        )
    stale = False
    try:
        looker.sync()  # Desktop shows the files as they are, for the assessment's captures
    except bridge.BridgeError as exc:
        stale = True
        report.add(IssueSeverity.INFO, "refine", "desktop",
                   f"Desktop couldn't reload the report after the layout stage ({exc}): it is reopened.")
    return {"layout_seen": seen, "layout_findings": left, "layout_looked": looked, "layout_round": state.round,
            "data_counts": counts, "desktop_stale": stale, "files_at": Workspace(pbip_path).snapshot(),
            "issues": report.issues}


def _layout_due(state: MigrationState, project: Project) -> list[Page]:
    """The pages the layout stage is to look at: those with Tableau screenshots (the judge's
    pages) whose files changed since it last looked at them, every one the first time."""

    assert state.pbip_path is not None
    project_dir = Path(state.pbip_path).parent
    return [page for page in project.pages if state.references.get(page.display_name)
            and page_fingerprint(project_dir, page.name) != state.layout_seen.get(page.display_name)]


def _layout_lines(page: Page, counts: dict[str, int], reference: dict) -> list[str]:
    """One line per visual of ``page`` for the layout agent: where it is, where Tableau had it,
    its data."""

    def box(b) -> str:
        return "(" + ", ".join(f"{v:.0f}" for v in b) + ")" if b else "(none)"

    lines = []
    for v in sorted(page.visuals, key=lambda v: v.z):
        key = count_key(page.display_name, v.name)
        data = f"{counts[key]} group(s)" if key in counts else ("none of its own" if v.visual_type == "textbox" else "unknown")
        lines.append(f"- {v.name}: {describe(v)}{' [hidden]' if v.hidden else ''}, sheet {v.sheet or '-'}: now "
                     f"{box(v.position)} z {v.z}; Tableau {box(reference.get(key))}; data {data}")
    return lines


def assess(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Measure the project: every source of evidence but the visual judge, as one list of problems
    (refine.problems); and capture the pages the judge is to look at (``judge_pages`` judges them).

    From the files: the checks derived from the workbook, the validators, the calculations the
    first pass left untranslated, and the layout checks (refine.layout), with what the layout stage
    left on the pages it finished looking at this time (on the others, what it left before is
    carried over). With Desktop open, also its engine (broken measures, a refresh that failed:
    measured when it opened the project), the data facts of every page and the captures. The judge looks again only at pages the round changed (every page after a model
    change, or the first time): the others keep their findings, so its noise doesn't move problems
    nobody touched. A page due that can't be captured (its picture never came out done, DEVLOG
    2026-12-08) isn't measured either. While Desktop refuses the project, what only Desktop
    measures isn't measured. Reconcile carries the problems that weren't measured over.
    """

    assert state.workbook is not None and state.pbip_path is not None
    project_dir = Path(state.pbip_path).parent
    project = read_project(project_dir)
    expected = derive_expectations(state.workbook, Path(state.input_path).name)
    report = MigrationReport()
    measured = ["derived", "validator", "model"]
    if state.desktop_status in ("open", "refused"):
        measured.append("desktop")
    data: dict[str, str] = {}
    shots: dict[str, pictures.PageShot] = {}
    unmeasured: list[str] = []
    load_times = dict(state.load_times)
    data_counts = dict(state.data_counts)
    if state.desktop_status == "open" and state.desktop_pid is not None:
        measured.append("engine")
        data, counts, note = _data_facts(state.desktop_pid, project)
        if note:
            report.add(IssueSeverity.INFO, "refine", "data", note)
        else:
            measured.append("data")
            data_counts = counts
        shots, unmeasured, load_times = _capture_pages(state, runtime, project, expected.sheets, report)
        measured.append("judge")
    found = findings(
        project,
        derived=failures(score_structural(expected, project)),
        validators=validator_failures(state.pbip_path),
        desktop=state.model_facts,
        untranslated=untranslated_failures(state.untranslated, project_dir),
        data=data,
    )
    # The layout stage's leftovers count in the assessment of the round it ran in, for the pages
    # it finished looking at; a page it didn't look at this time keeps what it had.
    looked = set(state.layout_looked) if state.layout_round == state.round else set()
    left = {key: found_left for key, found_left in state.layout_findings.items() if key.split("::", 1)[0] in looked}
    found += layout_problems(project, check_project(project, data_counts, state.layout_reference), left)
    measured.append("layout")
    unmeasured += [f"{page.display_name}::{LAYOUT_LEFT_CHECK}" for page in project.pages if page.display_name not in looked]
    return {"findings": found, "measured": measured, "unmeasured": unmeasured, "shots": shots,
            "load_times": load_times, "data_counts": data_counts, "issues": report.issues}


def _keep_round_shot(capture: Path, keep: Path) -> None:
    """Keep a copy of a round's capture for the supervisor UI. Losing it loses a picture, never the
    round."""

    try:
        keep.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(capture, keep)
    except OSError:
        pass


def _capture_pages(
    state: MigrationState, runtime: Runtime[MigrationContext], project: Project, sheets: list,
    report: MigrationReport,
) -> tuple[dict[str, pictures.PageShot], list[str], dict[str, str]]:
    """The pages the judge is to look at, captured (page -> its capture); the key prefixes of the
    pages due that can't be judged ("<page>::judge:"); and the slow visuals' load times
    ("<page>::visual '<name>'" -> detail).

    A page is judged again where the round changed it (or the model, or it was never judged);
    elsewhere its findings and load times stand. Pages due are captured once their own visuals
    are done (:class:`t2pbi.desktop.session.PageCapturer`: at most ``max_page_wait`` each, then
    captured anyway with the judge told what was still loading). A page due that can't be judged
    (its picture never settled) isn't measured this round: reconcile carries its problems over as
    they were, neither found again nor resolved."""

    assert state.pbip_path is not None and state.desktop_pid is not None
    by_sheet = {sheet.name for sheet in sheets}
    work = pictures.work_dir(state.out_dir)
    workspace = Workspace(state.pbip_path)
    # The definition only: Desktop writes its own settings beside it (.pbi) whenever it opens.
    model_changed = workspace.changed(f"{workspace.model_folder}/definition")
    shots: dict[str, pictures.PageShot] = {}
    unmeasured: list[str] = []
    due = []
    for page in project.pages:
        if not state.references.get(page.display_name) or page.display_name not in by_sheet:
            continue
        if (page.display_name not in state.judge_scores or model_changed
                or workspace.changed(f"{workspace.report_folder}/definition/pages/{page.name}")):
            due.append(page)
    captured = tuple(f"{page.display_name}::" for page in due)
    load_times = {k: v for k, v in state.load_times.items() if not k.startswith(captured)} if captured else dict(state.load_times)
    if not due:
        return shots, unmeasured, load_times
    with PageCapturer(state.desktop_pid, Path(state.pbip_path), work / "desktops",
                      page_wait=runtime.context.max_page_wait) as capturer:
        for page in due:
            try:
                capture = capturer.capture(page, pictures.shot_path(work, page.name))
            except bridge.BridgeError as exc:
                report.add(IssueSeverity.INFO, "refine", page.display_name, f"Not judged: screenshot failed: {exc}.")
                unmeasured.append(f"{page.display_name}::{JUDGE_CHECK}")
                continue
            if capture.load_times:
                load_times |= {f"{page.display_name}::visual '{load.visual}'": load.describe() for load in capture.load_times}
                report.add(
                    IssueSeverity.WARNING if capture.loading else IssueSeverity.INFO, "refine", page.display_name,
                    "Slow to load in Power BI Desktop: " + "; ".join(
                        f"'{load.visual}' ({load.visual_type}) "
                        + (f"about {load.seconds:.0f} s" if load.done else f"still loading after {load.seconds:.0f} s")
                        for load in capture.load_times) + ".",
                )
            shot = pictures.PageShot(page_id=page.name, path=str(capture.path), loading=capture.loading,
                                     own_desktop=capture.own_desktop)
            _keep_round_shot(Path(capture.path), pictures.round_shot_path(work, state.round, page.name))
            why = pictures.judgeable(capture)
            if why is not None:
                report.add(IssueSeverity.INFO, "refine", page.display_name,
                           f"Not judged: {why}{pictures.captured_where(shot)}.")
                unmeasured.append(f"{page.display_name}::{JUDGE_CHECK}")
                continue
            shots[page.display_name] = shot
    return shots, unmeasured, load_times


def judge_pages(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """The visual judge (refine.judge): each page ``assess`` captured, against the user's Tableau
    screenshots and the workbook's facts, element by element, two pages at a time. Its findings
    join the assessment's, at the severity it gives them.

    Independent of the refinement agent (the owner's decision, 2026-12-08): it is given the
    project the agent left, never what the agent said. Pages not judged again keep their judge
    problems as they were (copied, severity and all). A page whose judgement fails isn't
    measured, and an earlier finding the judge didn't answer is carried over: reconcile neither
    finds them again nor resolves them. While Desktop can't measure, nothing is judged."""

    assert state.workbook is not None and state.pbip_path is not None
    if "judge" not in state.measured:
        return {"issues": []}
    project_dir = Path(state.pbip_path).parent
    project = read_project(project_dir)
    files = ReportFiles(project_dir)
    earlier = [p for p in state.problems if p.source is ProblemSource.JUDGE and p.status != "resolved"]
    not_measured = tuple(state.unmeasured)
    carried = [p for p in earlier if p.scope not in state.shots and not (not_measured and p.key.startswith(not_measured))]
    inputs = []
    for name, shot in state.shots.items():
        try:
            powerbi = files.overview(name)
        except ReportFileError as exc:
            powerbi = {"error": str(exc)}
        inputs.append(JudgeInputs(
            page=name,
            page_id=shot.page_id,
            tableau_images=[Path(ref) for ref in state.references.get(name, [])],
            tableau=tableau_facts(state.workbook, name),
            inventory=inventory(state.workbook, project.page(name), name),
            powerbi_image=Path(shot.path),
            powerbi=powerbi,
            data_facts=[p.detail for p in state.findings if p.source is ProblemSource.DATA and p.scope == name],
            loading=shot.loading,
            known={p.key: p.detail for p in state.findings if p.scope == name},
            previous={p.key: (p.severity, p.detail) for p in earlier if p.scope == name},
            intent=state.intents.get(name, ""),
            counts={key.split("::", 1)[1]: n for key, n in state.data_counts.items() if key.startswith(f"{name}::")},
            layout={p.key: p.detail for p in state.findings
                    if p.scope == name and p.source is ProblemSource.LAYOUT and not p.soft},
            layout_owned=state.layout_round == state.round and name in state.layout_looked,
        ))
    judged = judge_all(runtime.context.chat_model, inputs)

    report = MigrationReport()
    work = pictures.work_dir(state.out_dir)
    scores, intents = dict(state.judge_scores), dict(state.intents)
    unmeasured = list(state.unmeasured)
    found: dict[str, tuple[int, str]] = {}
    for page, judgement in zip(inputs, judged):
        where = pictures.captured_where(state.shots[page.page])
        if judgement.score is None:  # the call failed, or its answer had no JSON or no score
            report.add(IssueSeverity.WARNING, "refine", page.page, f"Not judged: {judgement.error}{where}.")
            report_unusable(f"judge: {page.page}", f"not judged: {judgement.error}")
            unmeasured.append(f"{page.page}::{JUDGE_CHECK}")
            continue
        if judgement.dropped:
            report_unusable(f"judge: {page.page}", f"{len(judgement.dropped)} item(s) of its answer couldn't be used: "
                            + "; ".join(judgement.dropped)[:400])
        relabelled, notes = relabel_missing(judgement.found, page.page, page.inventory, page.counts)
        kept, dropped = drop_covered(relabelled, page.page, page.inventory, page.known, page.layout_owned)
        dropped = [*notes, *dropped]
        scores[page.page] = judgement.score
        if judgement.intent:
            intents[page.page] = judgement.intent
        unmeasured += judgement.unanswered
        found |= kept
        record = pictures.judgement_path(work, state.round, page.page_id)
        write_judgement(record, page, judgement, kept, dropped)
        counts = ", ".join(f"S{n}: {sum(sev == n for sev, _ in kept.values())}" for n in range(1, 5)
                           if any(sev == n for sev, _ in kept.values()))
        report.add(
            IssueSeverity.INFO, "refine", page.page,
            f"Judge: {judgement.score}/10 against Tableau{where}; {len(kept)} finding(s)"
            + (f" ({counts})" if counts else "") + ".",
            detail="; ".join([*(f"S{sev} {key.split('::', 1)[1]}: {note}" for key, (sev, note) in kept.items()),
                              f"the whole judgement: {record}"]),
        )
    return {"findings": [*state.findings, *carried, *judge_problems(project, found)], "unmeasured": unmeasured,
            "judge_scores": scores, "intents": intents, "issues": report.issues}


def reconcile(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """Go through the whole list again with what the assessment found (refine.problems): resolved,
    still open, new, set aside. Then record the round: a git commit of its files, the layout
    stage's changes included (round 0: the first pass and its layout, or the baseline commit when
    the layout stage changed nothing), and an entry in the round log."""

    assert state.pbip_path is not None
    problems, outcome = reconcile_problems(
        state.problems, state.findings, state.measured, round_no=state.round, targets=state.round_targets,
        skipped=state.round_skipped, max_attempts=runtime.context.max_attempts, unmeasured=state.unmeasured,
    )
    outcome.opened = state.desktop_status == "open"
    outcome.summary = state.agent_summary
    workspace = Workspace(state.pbip_path)
    report = MigrationReport()
    layout = state.layout_looked if state.layout_round == state.round else []
    if state.round == 0:
        outcome.commit = workspace.commit(_round_message(outcome, layout)) or state.refine_baseline
        if state.refine_baseline and outcome.commit != state.refine_baseline:
            outcome.changed = workspace.changed_files(state.refine_baseline, outcome.commit)
        open_now = rank(problems)
        counts = ", ".join(f"S{n}: {sum(p.severity == n for p in open_now)}" for n in range(5)
                           if any(p.severity == n for p in open_now))
        report.add(
            IssueSeverity.INFO, "refine", "problems",
            f"Found {len(open_now)} problem(s) to work on ({counts or 'none'}).",
            detail="; ".join(p.summary for p in open_now[:20]) or None,
        )
    else:
        outcome.said = dict(state.round_said)
        outcome.commit = workspace.commit(_round_message(outcome, layout)) or workspace.head()
        before = state.rounds[-1].commit if state.rounds else None
        if before and outcome.commit and outcome.commit != before:
            outcome.changed = workspace.changed_files(before, outcome.commit)
        report.add(
            IssueSeverity.INFO, "refine", f"round {state.round}",
            f"Round {state.round}: {len(outcome.resolved)} resolved, {len(outcome.new)} new, "
            f"{len(outcome.still_open)} of its targets still open, {len(outcome.parked)} set aside "
            f"(commit {outcome.commit}).",
            detail="; ".join(
                f"{label}: {', '.join(keys)}" for label, keys in
                (("resolved", outcome.resolved), ("new", outcome.new), ("still open", outcome.still_open),
                 ("set aside", outcome.parked)) if keys
            ) or None,
        )
    return {"problems": problems, "rounds": [*state.rounds, outcome], "files_at": outcome.commit or state.files_at,
            "issues": report.issues}


def plan_round(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """The next round's problems: the most severe on the list, then the ones that reach more pages
    (refine.problems.rank). The agent decides how to group them."""

    picked = _picked(state)
    targets = [p for p in rank(state.problems) if not picked or p.key in picked][: runtime.context.round_size]
    round_no = state.round + 1
    report = MigrationReport()
    update: dict = {}
    if not targets and state.extensions and not picked:  # extended, no open problem left: retry those set aside
        targets = retryable(state.problems)[: runtime.context.round_size]
        again = {p.key: p.model_copy(update={"status": "open", "attempts": 0, "note": f"retried (was set aside: {p.note})"})
                 for p in targets}
        targets = list(again.values())
        update["problems"] = [again.get(p.key, p) for p in state.problems]
        latest = state.extensions[-1]
        update["extensions"] = [*state.extensions[:-1],
                                latest.model_copy(update={"retried": [*latest.retried, *again]})]
        report.add(IssueSeverity.INFO, "refine", f"round {round_no}",
                   f"Round {round_no}: no open problem left; retrying {len(targets)} set aside.")
    report.add(
        IssueSeverity.INFO, "refine", f"round {round_no}", f"Round {round_no}: {len(targets)} problem(s).",
        detail="; ".join(p.summary for p in targets),
    )
    return {
        **update,
        "round": round_no,
        "round_targets": [p.key for p in targets],
        "agent_summary": "",
        "agent_error": None,
        "round_skipped": {},
        "round_said": {},
        "issues": report.issues,
    }


def fix_round(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """One agent conversation for the round's problems. It plans which share a cause, edits the
    report's PBIR files and the model's measures and calculated columns (each save validated, a
    model save also by Desktop's engine), and reports on each problem; the assessment after the
    round measures what it achieved."""

    assert state.workbook is not None and state.pbip_path is not None
    pbip_path, workbook = state.pbip_path, state.workbook
    project_dir = Path(pbip_path).parent
    files = ReportFiles(project_dir)
    model = ModelFiles(project_dir)
    workspace = Workspace(pbip_path)
    by_key = {p.key: p for p in state.problems}
    targets = [by_key[k] for k in state.round_targets if k in by_key]
    others = [p for p in rank(state.problems) if p.key not in set(state.round_targets)]
    parked = [p for p in state.problems if p.status == "parked"]
    evidence, images = _round_evidence(state, targets, files, model)
    brief = build_round_brief(state.round, targets, others, parked, evidence, images)
    workbook_file = Path(state.input_path).name

    def check_issues() -> str:
        layout = check_project(read_project(project_dir), state.data_counts, state.layout_reference)
        now = {
            **derived_failures(workbook, workbook_file, project_dir), **validator_failures(pbip_path),
            **untranslated_failures(state.untranslated, project_dir),
            **{key: detail for key, (_, detail) in layout.items()},
        }
        return _check_report(targets, now, {p.key for p in state.findings})

    pid = state.desktop_pid if state.desktop_status == "open" else None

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
    probe = _desktop_probe(state, context.max_desktop_probes) if state.desktop_status == "refused" else None
    tools = make_tools(files, None, lambda: report_errors(pbip_path), check_issues, model, model_errors, probe)
    run = run_agent(context.chat_model, tools, brief, context.max_round_steps)
    said = round_report(run.text, state.round_targets)
    skipped = {key: why for key, (status, why) in said.items() if status == "SKIPPED" and why}
    report = MigrationReport()
    detail = "; ".join(f"{status} {key}{f': {why}' if why else ''}" for key, (status, why) in said.items()) or None
    cost = f"{run.model_calls} model call(s), {run.usage}"
    if run.error:
        report.add(IssueSeverity.WARNING, "refine", f"round {state.round}",
                   f"Agent run ended early: {run.error} ({cost}).", detail=detail)
        report_unusable(f"agent: round {state.round}", f"its run ended early: {run.error}")
    else:
        report.add(
            IssueSeverity.INFO, "refine", f"round {state.round}",
            f"Agent ({cost}; {run.tool_calls} tool call(s)): {run.summary or 'no summary'}", detail=detail,
        )
    return {"agent_summary": run.summary, "agent_error": run.error, "round_skipped": skipped, "round_said": said,
            "files_at": workspace.snapshot(),
            "issues": report.issues}


# The sources check_issues measures in the files; the others need Desktop or the judge (and the
# layout checks, but not what the layout agent left, which needs a look).
_FILE_SOURCES = {ProblemSource.DERIVED, ProblemSource.VALIDATOR, ProblemSource.MODEL}


def _check_report(targets: list[Problem], now: dict[str, str], known: set[str]) -> str:
    """What the agent's check_issues says: each target, by its number, as the files show it now
    (still failing, passing) or as measured only after the round (the judge, the data, Desktop's
    engine: not checkable here, so not a reason to call it fixed); and what fails now that didn't
    at the last assessment."""

    lines = ["The round's problems:"]
    for n, problem in enumerate(targets, 1):
        checkable = problem.source in _FILE_SOURCES or (problem.source is ProblemSource.LAYOUT and not problem.soft)
        if not checkable:
            lines.append(f"- {n}. {problem.key}: can't be checked from the files ({problem.source.value}); "
                         "it is measured after the round, so this check says nothing about it.")
        else:
            lines.append(f"- {n}. {problem.key}: {'still failing' if problem.key in now else 'passes now'}")
    broke = [f"- {k}: {v}" for k, v in now.items() if k not in known]
    if broke:
        lines += ["Failing now, and not at the last assessment:", *broke]
    return "\n".join(lines)


def _round_evidence(
    state: MigrationState, targets: list[Problem], files: ReportFiles, model: ModelFiles
) -> tuple[list[tuple[str, str]], list[tuple[str, Path]]]:
    """The evidence for a round's targets, as titled sections and labelled images: per page, the
    Tableau facts, what the page shows now and what the first pass reported; per model object,
    its TMDL, what Tableau computes and the translator's rules; and what Desktop said if it
    refuses the project. At most four pages and six images, the most severe first."""

    assert state.workbook is not None and state.pbip_path is not None and state.model is not None
    workbook = state.workbook
    sections: list[tuple[str, str]] = []
    images: list[tuple[str, Path]] = []
    project = read_project(Path(state.pbip_path).parent)
    work = pictures.work_dir(state.out_dir)

    pages = list(dict.fromkeys(p.scope for p in targets if p.level in ("page", "visual")))[:4]
    for page in pages:
        try:
            now = files.overview(page)
        except ReportFileError as exc:
            now = {"error": str(exc)}
        reported = [f"- {i.severity.value}: {i.message}" for i in state.issues
                    if i.stage in ("visual", "dashboard") and i.object_name == page and i.severity is not IssueSeverity.INFO]
        text = ""
        if state.intents.get(page):
            text += f"What the page is for (the visual judge's reading of the Tableau original): {state.intents[page]}\n\n"
        text += "Tableau original (facts from the workbook):\n" + json.dumps(tableau_facts(workbook, page), indent=1, ensure_ascii=False)
        text += "\n\nPower BI page now:\n" + json.dumps(now, indent=1, ensure_ascii=False)
        if reported:
            text += "\n\nWhat the first pass reported about it:\n" + "\n".join(reported)
        slow = [f"- {key.split('::', 1)[1]}: {detail}" for key, detail in state.load_times.items()
                if key.startswith(f"{page}::")]
        if slow:
            text += ("\n\nSlow to load in Power BI Desktop (context: a slow visual isn't a problem to fix "
                     "unless the list says so):\n" + "\n".join(slow))
        sections.append((f"Page '{page}'", text))
        for n, ref in enumerate(state.references.get(page, []), 1):
            images.append((f"Image: '{page}' in Tableau (view {n}).", Path(ref)))
        page_id = _page_id(project, page)
        shot = pictures.shot_path(work, page_id) if page_id else None
        if shot is not None and shot.is_file():
            images.append((f"Image: '{page}' in Power BI now.", shot))

    calcs = {c.display_name: c for ds in workbook.datasources for c in ds.calculated_fields}
    objects = [p for p in targets if p.level == "model" and object_name(p.check)]
    if objects:
        sections.append(("The model (as the first pass wrote it)", expression_translator.schema_context(
            state.model, workbook.display_names(), workbook.ambiguous_names())))
        views = expression_translator.view_contexts(workbook, state.model)
    for problem in objects:
        name = object_name(problem.check) or ""
        table = next((t for t in model.tables() if model.find(t, name) is not None), None)
        text = model.read_object(table, name) if table else "(not in the model now)"
        calc = calcs.get(name)
        if calc is not None:
            text += f"\n\nTableau computes ({'per row' if calc.row_level else 'an aggregate'}): {calc.formula}"
            view = views.get(strip_brackets(calc.name))
            if view:
                text += f"\n{view}"
            text += "\n\nThe translator's rules:\n" + expression_translator.translation_rules(calc.row_level)
        sections.append((f"{problem.check.rsplit(': ', 1)[-1]}" + (f" on table '{table}'" if table else ""), text))

    if any(p.source is ProblemSource.DESKTOP for p in targets):
        text, image = project_evidence(state.desktop_refusal, model)
        sections.append(("Power BI Desktop refuses the project", text))
        if image is not None:
            images.insert(0, ("Image: Desktop's refusal dialog.", image))
    return sections, images[:6]


def finalize_refine(state: MigrationState, runtime: Runtime[MigrationContext]) -> dict:
    """End refinement on the latest build (the owner's decision, 2026-12-09): rounds aren't scored,
    and each is taken to improve the project, so it ends on the latest round that opens and
    validates (refine.problems.final_round). Normally that is the last round, already committed.
    A later round Desktop refused or that left a validator error is undone here (its commit stays
    in the history), and so is a round that couldn't be assessed (Desktop lost after it). Close
    Desktop and report the rounds and what's left. If the LLM stopped answering on the way to
    another end than ``stop_without_llm`` (Desktop lost after the agent lost the LLM), say so as
    the run's error too: the CLI exits 2."""

    assert state.pbip_path is not None
    if state.desktop_pid is not None:
        bridge.close(state.desktop_pid)
    report = MigrationReport()
    stopped = runtime.context.llm_breaker.reason if state.llm_stopped is None else None
    workspace = Workspace(state.pbip_path)
    final = final_round(state.rounds, state.problems)
    last = state.rounds[-1] if state.rounds else None
    if final is not None:
        why = "the latest"
        if final is not last:
            why = f"the latest that opens and validates (round {last.round} doesn't)" if last else why
        elif workspace.diff().strip():
            why = "the latest assessed (the changes after it couldn't be assessed)"
        commit = None
        if final.commit and why != "the latest":
            workspace.restore(final.commit)
            commit = workspace.commit(f"Final: round {final.round}, {why}")
        report.add(IssueSeverity.INFO, "refine", "summary", f"The project ends on round {final.round}, {why}"
                   + (f" (commit {commit})" if commit else "") + ".")
    lines = [f"round {r.round}: {len(r.resolved)} resolved, {len(r.new)} new, {len(r.open)} open"
             + ("" if r.opened else " (Desktop refused it)") for r in state.rounds]
    report.add(
        IssueSeverity.INFO, "refine", "summary",
        f"Refinement ran {max(len(state.rounds) - 1, 0)} round(s): {sum(len(r.resolved) for r in state.rounds)} "
        f"problem(s) resolved, {sum(len(r.new) for r in state.rounds)} new found on the way.",
        detail="; ".join(lines) or None,
    )
    if final is not None and not final.opened:
        report.add(
            IssueSeverity.WARNING, "refine", PROJECT,
            "The project still doesn't open in Power BI Desktop, so its pages couldn't be assessed with "
            "Desktop's evidence.",
        )
    if final is not None:
        by_key = {p.key: p for p in state.problems}
        left = [by_key[k] for k in final.open if k in by_key]
        for problem in sorted(left, key=lambda p: (p.severity, p.key))[:30]:
            report.add(
                IssueSeverity.WARNING if problem.severity <= 1 else IssueSeverity.INFO, "refine", problem.scope,
                f"Still open: S{problem.severity} {problem.check}" + (f" (set aside: {problem.note})" if problem.status == "parked" else ""),
                detail=problem.detail or None,
            )
    update: dict = {"desktop_pid": None, "final_round": final.round if final else None,
                    "files_at": workspace.snapshot() if workspace.exists else state.files_at}
    if stopped is not None:
        report.add(IssueSeverity.ERROR, "llm", "LLM", f"The LLM (Azure OpenAI) isn't answering: {stopped}. "
                   "Refinement stopped; the project ends on its latest round that opens and validates.")
        update["llm_stopped"] = stopped
    return {**update, "issues": report.issues}


def write_handover(state: MigrationState) -> dict:
    """The run's deliverables beside the project, at the end of every run that opened Desktop: the
    handover brief a developer picks the work up from (refine.handover: what each page is for,
    the data and the model, what is still open and why), and the problem ledger, every problem
    found and what became of it (refine.ledger), as JSON and CSV."""

    if state.pbip_path is None or state.workbook is None:
        return {"issues": []}
    pbip = Path(state.pbip_path)
    project_dir = pbip.parent
    rows = ledger(state.problems, state.rounds)
    write_ledger(rows, project_dir / "problems.json", project_dir / "problems.csv")
    brief = render_handover(HandoverInputs(
        workbook_file=Path(state.input_path).name, workbook=state.workbook, model=state.model,
        project=read_project(project_dir), project_dir=project_dir, pbip_path=pbip,
        desktop_status=state.desktop_status, problems=state.problems, rounds=state.rounds, ledger=rows,
        intents=state.intents, judge_scores=state.judge_scores, screenshots=set(state.references),
        final_round=state.final_round, issues=state.issues,
        pauses=[f"{p.detail.rstrip('. ')}; decided: {p.decision or 'nothing'}" for p in state.pauses],
        extensions=[f"after round {e.after_round}: {e.rounds} more round(s) asked"
                    + (f", only on the {len(e.problems)} problem(s) picked" if e.problems else "")
                    + (f"; {len(e.retried)} problem(s) set aside retried" if e.retried else "")
                    + (f"; the changes made after it ended kept as commit `{e.kept}`" if e.kept else "")
                    for e in state.extensions],
    ))
    (project_dir / "handover.md").write_text(brief, encoding="utf-8")
    report = MigrationReport()
    report.add(IssueSeverity.INFO, "handover", "handover",
               f"Handover written: handover.md and the problem ledger, problems.csv ({len(rows)} problem(s)), "
               f"in {project_dir}.")
    return {"issues": report.issues}


def _round_message(outcome: RoundOutcome, layout: list[str] | None = None) -> str:
    """Subject ``Round <k>: <summary>``, cut at a word to fit git's 72 characters; the body lists
    the pages the layout stage looked at, and what the assessment after the round found."""

    default = "layout of the first pass" if outcome.round == 0 else "agent changes"
    subject = f"Round {outcome.round}: {outcome.summary or default}"
    body = []
    if len(subject) > 72:
        subject = subject[:71].rsplit(" ", 1)[0] + "…"
        body.append(outcome.summary)
    if layout:
        body.append("Layout: " + ", ".join(layout))
    for label, keys in (("Resolved", outcome.resolved), ("New", outcome.new),
                        ("Targeted, still open", outcome.still_open), ("Set aside", outcome.parked)):
        if keys:
            body.append(f"{label}: " + "; ".join(keys))
    return subject + ("\n\n" + "\n".join(body) if body else "")


def _data_facts(
    pid: int, project: Project, pages: list[str] | None = None,
) -> tuple[dict[str, str], dict[str, int], str | None]:
    """Visuals with no data, from Desktop's model engine: ``{"<page>::data: ...": detail}``; each
    visual's group count (t2pbi.fidelity.data.count_key); and why they couldn't be checked (then
    both empty)."""

    try:
        found = asyncio.run(query_visual_data(pid, project, pages))
    except Exception as exc:  # noqa: BLE001 - unchecked data degrades to the other checks
        return {}, {}, f"Data not checked: the model engine couldn't be queried ({exc})"
    return {fact.key: fact.detail for fact in found.facts}, found.counts, None


def _engine_facts(pid: int, project_dir: Path, refresh_error: str | None = None) -> tuple[dict[str, str], str | None]:
    """What Desktop's model engine finds wrong with the model it loaded (broken measures, a failed
    refresh), keyed as model validator errors; and why the measures couldn't be checked."""

    measures = {name: table for name, (table, _) in read_project(project_dir).measures.items()}
    try:
        broken = asyncio.run(broken_measures(pid, measures))
    except Exception as exc:  # noqa: BLE001 - unchecked measures degrade to the other checks
        return engine_failures({}, refresh_error), f"Measures not checked: the model engine couldn't be queried ({exc})"
    return engine_failures(broken, refresh_error), None


def _page_id(project: Project, display_name: str) -> str | None:
    return next((page.name for page in project.pages if page.display_name == display_name), None)


# --------------------------------------------------------------------------------------------
# Routers
# --------------------------------------------------------------------------------------------

ExpressionRoute = Literal["translate", "nothing_to_translate"]
RepairRoute = Literal["repair", "done", "llm_lost", "pause"]
VisualsRoute = Literal["done", "llm_lost", "pause"]
LLMStopRoute = Literal["finalize", "end"]
OutputValidationRoute = Literal["validate", "skip"]
RefineRoute = Literal["refine", "done", "pause"]
DataRoute = Literal["packaged_data", "source_connections"]
DesktopRoute = Literal["desktop", "skip"]
RoundRoute = Literal["round", "done", "llm_lost", "pause"]
SyncRoute = Literal["layout", "measure", "lost"]
LayoutRoute = Literal["layout", "measure"]
AfterLayoutRoute = Literal["measure", "reopen", "llm_lost", "pause"]
StartRoute = Literal["ingest", "recover", "extend"]
ExtendRoute = Literal["round", "done", "pause"]
# Where a paused run goes on, or ends (``pause`` works it out from the state).
PauseRoute = Literal["translate_expressions", "map_visuals", "assemble", "open_desktop", "close_desktop",
                     "plan_round", "sync_desktop", "finalize_refine"]


def route_expressions(
    state: MigrationState, runtime: Runtime[MigrationContext]
) -> ExpressionRoute:
    """After model mapping: translate the calculated fields with the LLM, or move on."""

    return "translate" if state.pending_expressions else "nothing_to_translate"


def route_after_expression_validation(state: MigrationState, runtime: Runtime[MigrationContext]) -> RepairRoute:
    """Loop back for a repair pass while any field is still pending (validation clears the
    pending set once the attempt budget is spent, so this always terminates). Stop if the LLM
    stopped answering: a repair pass, and every step after, would only fail the same way."""

    if runtime.context.llm_breaker.reason is not None:
        return _lost(runtime)
    if state.pending_expressions and _pause_due(state, runtime):
        return "pause"
    return "repair" if state.pending_expressions else "done"


def route_after_visuals(state: MigrationState, runtime: Runtime[MigrationContext]) -> VisualsRoute:
    """Write the project, unless the LLM stopped answering while sheets were being routed."""

    return _lost(runtime) if runtime.context.llm_breaker.reason is not None else "done"


def route_after_llm_stop(state: MigrationState) -> LLMStopRoute:
    """No project yet (the first pass): the run ends. A project written (refinement): it ends on
    its latest round that opens and validates."""

    return "finalize" if state.pbip_path is not None else "end"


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

    if not (runtime.context.refine and state.desktop_status in ("open", "refused")):
        return "done"
    return "pause" if _pause_due(state, runtime) else "refine"


def route_rounds(state: MigrationState, runtime: Runtime[MigrationContext]) -> RoundRoute:
    """After reconciling the list: another round while there are problems the agent can work on
    and rounds are left (a fixed budget, ``max_rounds``). Rounds aren't scored or compared (the
    owner's decisions, 2026-12-08 and 2026-12-09): the judge looks again at every page a round
    changed and finds more there, mostly what was always there. Not if the LLM stopped answering
    (the judge or the agent): refinement ends there, the round just reconciled included."""

    context = runtime.context
    if context.llm_breaker.reason is not None:
        return _lost(runtime)
    if state.desktop_status == "unavailable" or not _work_left(state) or state.round >= context.max_rounds:
        return "done"
    return "pause" if _pause_due(state, runtime) else "round"


def route_after_extend(state: MigrationState, runtime: Runtime[MigrationContext]) -> ExtendRoute:
    """After taking a finished run back into refinement: its next round, after a pause first if
    its budget is spent (more can be added there); straight to its end if there is nothing to
    work on (whoever extends it checks that first)."""

    if not _work_left(state):
        return "done"
    return "pause" if _pause_due(state, runtime) else "round"


def _work_left(state: MigrationState) -> bool:
    """Problems the next round can take: open ones, and in a run extended after it finished,
    the ones set aside that the agent could still work on; in an extension whose problems the
    user picked, only the picks still open."""

    picked = _picked(state)
    if picked:
        return any(p.key in picked for p in rank(state.problems))
    return bool(rank(state.problems)) or (bool(state.extensions) and bool(retryable(state.problems)))


def _picked(state: MigrationState) -> set[str]:
    """The problems the user picked for the latest extension's rounds (none: the usual order)."""

    return set(state.extensions[-1].problems) if state.extensions else set()


def route_after_sync(state: MigrationState) -> SyncRoute:
    """After reopening Desktop: the layout stage on the pages the round changed, then assess the
    round; unless Desktop can't be used any more."""

    return "lost" if state.desktop_status == "unavailable" else route_layout(state)


def route_layout(state: MigrationState) -> LayoutRoute:
    """Before an assessment: the layout stage first while Desktop shows the project and a page it
    looks after (one with Tableau screenshots) changed since it last looked (every one the first
    time). Not while Desktop refuses the project: there is no drawn page to look at."""

    if state.desktop_status != "open" or state.pbip_path is None:
        return "measure"
    return "layout" if _layout_due(state, read_project(Path(state.pbip_path).parent)) else "measure"


def route_after_layout(state: MigrationState, runtime: Runtime[MigrationContext]) -> AfterLayoutRoute:
    """After the layout stage: assess; reopen Desktop first if it couldn't reload the report; stop
    if the LLM stopped answering."""

    if runtime.context.llm_breaker.reason is not None:
        return _lost(runtime)
    return "reopen" if state.desktop_stale else "measure"


def route_start(state: MigrationState) -> StartRoute:
    """A new run starts with ``ingest``; a run cut off mid-step and resumed, with ``recover``; a
    finished run given more rounds, with ``extend_refine``."""

    if state.recover is not None and state.recover.pending:
        return "recover"
    return "extend" if state.extend is not None and state.extend.pending else "ingest"


def route_after_recover(state: MigrationState) -> str:
    """After recovering a run: the step it was cut off in, or the one that prepares it."""

    assert state.recover is not None
    return state.recover.resume_to


def route_after_pause(state: MigrationState) -> PauseRoute:
    """After a pause: where the run goes on, or, told to finish, where it ends."""

    assert state.pause is not None
    return state.pause.finish_to if state.pause.decision == "finish" else state.pause.resume_to  # type: ignore[return-value]


def _lost(runtime: Runtime[MigrationContext]) -> Literal["llm_lost", "pause"]:
    """The LLM stopped answering: a run that can pause, pauses (the owner's decision, 2026-12-14),
    else it stops (``stop_without_llm``)."""

    return "pause" if runtime.context.pausable else "llm_lost"


def _pause_due(state: MigrationState, runtime: Runtime[MigrationContext]) -> bool:
    """The run can pause, and should: it has spent its budget, or the user asked for a pause
    (``t2pbi.control``). Checked only between steps, at the pause points: a round in progress
    finishes."""

    if not runtime.context.pausable:
        return False
    meter = runtime.context.budget_meter
    return (meter is not None and meter.exceeded) or control.pause_requested(state.out_dir)
