"""The migration graph: the one and only way a migration runs.

[route] marks a conditional edge and the label its router returns::

    START
      [recover] -> recover -> the step it was cut off in (or the one that prepares it)
      [extend]  -> extend_refine                (a finished run given more rounds)
                     [round] -> plan_round
                     [pause] -> pause
                     [done]  -> finalize_refine
      [ingest]
      -> ingest
           [packaged_data]      -> unpack_extracts -> map_model
           [source_connections] -> map_model
           [translate]            -> translate_expressions -> validate_expressions
                                                                 [repair]   -> translate_expressions
                                                                 [done]     -> map_visuals
                                                                 [llm_lost] -> stop_without_llm
           [nothing_to_translate] -> map_visuals
      -> map_visuals
           [done]     -> assemble
           [llm_lost] -> stop_without_llm
                           [end]      -> END              (first pass: no project written)
                           [finalize] -> finalize_refine  (refinement: its latest sound round)
    assemble
           [validate] -> validate_tmdl -> validate_pbir
                            [desktop] -> open_desktop
                                           [refine] -> prepare_workspace
                                                         [layout]  -> fix_layout
                                                         [measure] -> assess
                                           [done]   -> close_desktop -> write_handover -> END
                            [skip]    -> END
           [skip]     -> END
    fix_layout
           [measure]  -> assess
           [reopen]   -> sync_desktop
           [llm_lost] -> stop_without_llm
    assess -> judge_pages -> reconcile
                [round]    -> plan_round -> fix_round -> sync_desktop
                                                           [layout]  -> fix_layout
                                                           [measure] -> assess
                                                           [lost]    -> finalize_refine
                [done]     -> finalize_refine -> write_handover -> END
                [llm_lost] -> stop_without_llm

Every run proves the project opens in Power BI Desktop (``open_desktop``): a project the
validators pass can still be one Desktop won't load. The ``skip`` routes are for tests and
offline scoring only; the CLI always validates and always opens Desktop.

Refinement (``--refine``) works in rounds. Before each assessment, ``fix_layout`` (the layout
stage, refine.layout_agent) looks at each page a round changed (every page the first time) as
Desktop draws it and makes every visible visual readable in Tableau's arrangement; what it can't
fix that way goes on the list. ``assess`` measures everything (the files, the layout, Desktop's
engine and data) and captures the pages to judge, ``judge_pages`` has the visual judge review each
of them element by element against the Tableau original (refine.judge), and ``reconcile`` turns it
all into one issue list, ranked by severity, going through the whole list each time to see what
was resolved, what is still open and what is new (refine.problems). ``plan_round`` takes the most severe problems, ``fix_round`` gives
them to the agent in one conversation (it plans which share a cause), and ``sync_desktop`` reopens
Desktop for the next assessment. Every round is kept, as one git commit; a regression is a new
problem on the list. Rounds run while there is work the agent can do, up to ``max_rounds`` (a
fixed budget; rounds aren't scored). ``finalize_refine`` ends on the latest build, the latest
round that opens and validates.

An LLM that stops answering stops the run (``llm_lost`` -> ``stop_without_llm``, which records
why; t2pbi.llm.breaker): in the first pass before the project is written, in refinement on its
latest sound round. An unusable *answer* still only degrades the step that asked, and says so
(t2pbi.llm.events: every callback of the run sees it).

Every run that opened Desktop ends with ``write_handover``: the handover brief and the problem
ledger beside the project (refine.handover, refine.ledger).

A finished run can be given more rounds (``t2pbi resume --more-rounds N``; the owner's request,
2026-12-15): :func:`resume` starts it again at ``START`` with an ``Extension``, ``extend_refine``
takes it back into refinement where it ended, and its rounds work on the open problems first,
then retry the ones set aside.

New stages are new nodes; new decisions are new conditional edges. Keep loops and gates in the
graph, not inside nodes, so they stay visible (``build_graph().get_graph().draw_mermaid()``) and
checkpointable.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from t2pbi import control
from t2pbi.desktop import bridge
from t2pbi.graph import checkpoint, nodes
from t2pbi.graph.state import Extension, MigrationContext, MigrationState, Recovery
from t2pbi.ir.powerbi_ir import PBIModel
from t2pbi.mapping.report import IssueSeverity, MigrationReport

# Report stages whose first-pass errors refinement re-measures: the validators, Desktop (does it
# open the project, which measures its engine finds broken), and the calculations left untranslated.
_REMEASURED_STAGES = {"tmdl", "pbir", "desktop", "expression"}


@dataclass
class MigrationResult:
    """Typed view of the graph's final state, for callers that just want the outcome."""

    # None only when the run stopped (``stopped``) before writing the project.
    pbip_path: Path | None
    model: PBIModel
    report: MigrationReport
    # Errors still in the project when the run ended: ERROR issues, except that after refinement
    # the first pass's re-measured errors (validators, Desktop, untranslated calculations) are
    # replaced by the error-class problems still open in the round the project ends on (the agent
    # may have fixed some). Empty = a clean migration; the CLI exits 1 otherwise.
    errors: list[str] = field(default_factory=list)
    # Why the run stopped: the LLM stopped answering (in the first pass, with no project; in
    # refinement, on its latest round that opens and validates). The CLI exits 2. None: the run
    # went to its end.
    stopped: str | None = None
    # The run paused (nodes.pause): why, where it goes on, what it has spent. Resume it with
    # :func:`resume`; the CLI exits 3. None: it didn't.
    paused: dict | None = None


MigrationGraph = CompiledStateGraph[MigrationState, MigrationContext, MigrationState, MigrationState]

# The steps a recovered run can go on with: any step it can be cut off in (it is done again), and
# the two that reopen Desktop first.
RECOVERABLE = (
    "ingest", "unpack_extracts", "map_model", "translate_expressions", "validate_expressions", "map_visuals",
    "stop_without_llm", "assemble", "validate_tmdl", "validate_pbir", "open_desktop", "close_desktop",
    "prepare_workspace", "fix_layout", "assess", "judge_pages", "reconcile", "plan_round", "fix_round",
    "sync_desktop", "finalize_refine", "write_handover", "pause", "extend_refine",
)


def build_graph(checkpointer: object | None = None) -> MigrationGraph:
    """Build and compile the migration graph; with a ``checkpointer``, saved after every step, so
    it can pause and resume (t2pbi.graph.checkpoint)."""

    graph = StateGraph(MigrationState, context_schema=MigrationContext)

    graph.add_node("ingest", nodes.ingest)
    graph.add_node("unpack_extracts", nodes.unpack_extracts)
    graph.add_node("map_model", nodes.map_model)
    graph.add_node("translate_expressions", nodes.translate_expressions)
    graph.add_node("validate_expressions", nodes.validate_expressions)
    graph.add_node("map_visuals", nodes.map_visuals)
    graph.add_node("stop_without_llm", nodes.stop_without_llm)
    graph.add_node("assemble", nodes.assemble)
    graph.add_node("validate_tmdl", nodes.validate_tmdl)
    graph.add_node("validate_pbir", nodes.validate_pbir)
    graph.add_node("open_desktop", nodes.open_desktop)
    graph.add_node("close_desktop", nodes.close_desktop)
    graph.add_node("prepare_workspace", nodes.prepare_workspace)
    graph.add_node("fix_layout", nodes.fix_layout)
    graph.add_node("assess", nodes.assess)
    graph.add_node("judge_pages", nodes.judge_pages)
    graph.add_node("reconcile", nodes.reconcile)
    graph.add_node("plan_round", nodes.plan_round)
    graph.add_node("fix_round", nodes.fix_round)
    graph.add_node("sync_desktop", nodes.sync_desktop)
    graph.add_node("finalize_refine", nodes.finalize_refine)
    graph.add_node("write_handover", nodes.write_handover)
    graph.add_node("pause", nodes.pause)
    graph.add_node("recover", nodes.recover)
    graph.add_node("extend_refine", nodes.extend_refine)

    graph.add_conditional_edges(START, nodes.route_start,
                                {"ingest": "ingest", "recover": "recover", "extend": "extend_refine"})
    graph.add_conditional_edges("extend_refine", nodes.route_after_extend,
                                {"round": "plan_round", "pause": "pause", "done": "finalize_refine"})
    graph.add_conditional_edges("recover", nodes.route_after_recover, {
        name: name for name in RECOVERABLE
    })
    graph.add_conditional_edges(
        "ingest",
        nodes.route_packaged_data,
        {"packaged_data": "unpack_extracts", "source_connections": "map_model"},
    )
    graph.add_edge("unpack_extracts", "map_model")
    graph.add_conditional_edges(
        "map_model",
        nodes.route_expressions,
        {
            "translate": "translate_expressions",
            "nothing_to_translate": "map_visuals",
        },
    )
    graph.add_edge("translate_expressions", "validate_expressions")
    graph.add_conditional_edges(
        "validate_expressions",
        nodes.route_after_expression_validation,
        {"repair": "translate_expressions", "done": "map_visuals", "llm_lost": "stop_without_llm", "pause": "pause"},
    )
    graph.add_conditional_edges(
        "map_visuals",
        nodes.route_after_visuals,
        {"done": "assemble", "llm_lost": "stop_without_llm", "pause": "pause"},
    )
    graph.add_conditional_edges(
        "stop_without_llm",
        nodes.route_after_llm_stop,
        {"finalize": "finalize_refine", "end": END},
    )
    graph.add_conditional_edges(
        "assemble",
        nodes.route_output_validation,
        {"validate": "validate_tmdl", "skip": END},
    )
    graph.add_edge("validate_tmdl", "validate_pbir")
    graph.add_conditional_edges(
        "validate_pbir",
        nodes.route_desktop,
        {"desktop": "open_desktop", "skip": END},
    )
    graph.add_conditional_edges(
        "open_desktop",
        nodes.route_refine,
        {"refine": "prepare_workspace", "done": "close_desktop", "pause": "pause"},
    )
    graph.add_edge("close_desktop", "write_handover")
    graph.add_conditional_edges("prepare_workspace", nodes.route_layout, {"layout": "fix_layout", "measure": "assess"})
    graph.add_conditional_edges(
        "fix_layout", nodes.route_after_layout,
        {"measure": "assess", "reopen": "sync_desktop", "llm_lost": "stop_without_llm", "pause": "pause"},
    )
    graph.add_edge("assess", "judge_pages")
    graph.add_edge("judge_pages", "reconcile")
    graph.add_conditional_edges(
        "reconcile",
        nodes.route_rounds,
        {"round": "plan_round", "done": "finalize_refine", "llm_lost": "stop_without_llm", "pause": "pause"},
    )
    graph.add_edge("plan_round", "fix_round")
    graph.add_edge("fix_round", "sync_desktop")
    graph.add_conditional_edges(
        "sync_desktop", nodes.route_after_sync, {"layout": "fix_layout", "measure": "assess", "lost": "finalize_refine"},
    )
    graph.add_conditional_edges("pause", nodes.route_after_pause, {
        target: target for target in ("translate_expressions", "map_visuals", "assemble", "open_desktop",
                                      "close_desktop", "plan_round", "sync_desktop", "finalize_refine")
    })
    graph.add_edge("finalize_refine", "write_handover")
    graph.add_edge("write_handover", END)

    return graph.compile(checkpointer=checkpointer)


def recursion_limit(context: MigrationContext) -> int:
    """Graph steps one run may take: the straight path (the first layout stage and a reopen after
    it included), two per expression pass, and seven per round (plan, fix, reopen, layout, assess,
    judge, reconcile)."""

    return 36 + 2 * context.max_translation_attempts + 7 * context.max_rounds


def run_config(context: MigrationContext) -> dict:
    """The graph's run config for ``context``: its step limit, and the callbacks every model call
    reports to. The LLM breaker comes first: a call it stops never starts, so the other watchers
    (the live log) don't see it begin. Whatever runs the graph passes this."""

    meter = [context.budget_meter] if context.budget_meter is not None else []
    config: dict = {"recursion_limit": recursion_limit(context),
                    "callbacks": [context.llm_breaker, *meter, *context.callbacks]}
    if context.pausable:
        config["configurable"] = {"thread_id": checkpoint.THREAD_ID}
    return config


def migrate(
    input_path: str | Path,
    out_dir: str | Path,
    context: MigrationContext,
) -> MigrationResult:
    """Invoke the migration graph on one workbook and return its typed result. The context's
    chat model is required (``ingest`` refuses a run without one). A run that can pause
    (``context.pausable``) is saved in ``out_dir`` as it goes; when it pauses, the result says so
    (``paused``), and :func:`resume` carries it on."""

    if context.pausable:
        checkpoint.clear(out_dir)  # a new run: an earlier one saved in this folder is forgotten
        control.clear_requests(out_dir)  # and a stop or pause asked of it
    return _run(out_dir, context, MigrationState(input_path=str(input_path), out_dir=str(out_dir)))


class RunStatus(StrEnum):
    """What a saved run is waiting for (:func:`saved_status`)."""

    NONE = "none"  # nothing saved in that folder
    PAUSED = "paused"  # it paused (budget spent, LLM lost): resume answers the pause
    INTERRUPTED = "interrupted"  # it was cut off mid-step (a crash, a reboot, Ctrl+C): resume recovers it
    FINISHED = "finished"  # it went to its end


@dataclass
class SavedRun:
    """A run as it is saved in its folder: what it is waiting for, its state after its last
    finished step (plain values, as the checkpointer keeps them), the steps due next, what a pause
    asked the user (each interrupt's value), and the id of that checkpoint (it changes after every
    step: a reader can cache by it)."""

    status: RunStatus
    values: dict = field(default_factory=dict)
    next: tuple[str, ...] = ()
    interrupts: list[dict] = field(default_factory=list)
    checkpoint_id: str | None = None


def saved_run(out_dir: str | Path) -> SavedRun:
    """The run saved in ``out_dir`` (:class:`SavedRun`). Reading doesn't disturb a run that is
    going: the checkpoints are SQLite in WAL mode."""

    if not (checkpoint.run_dir(out_dir) / checkpoint.CHECKPOINTS).is_file():
        return SavedRun(RunStatus.NONE)
    with checkpoint.saver(out_dir) as saver:
        saved = build_graph(saver).get_state({"configurable": {"thread_id": checkpoint.THREAD_ID}})
    if not saved.values:
        return SavedRun(RunStatus.NONE)
    if saved.interrupts:
        status = RunStatus.PAUSED
    else:
        status = RunStatus.INTERRUPTED if saved.next else RunStatus.FINISHED
    return SavedRun(
        status=status,
        values=dict(saved.values),
        next=tuple(saved.next),
        interrupts=[dict(i.value) if isinstance(i.value, dict) else {"value": i.value} for i in saved.interrupts],
        checkpoint_id=(saved.config or {}).get("configurable", {}).get("checkpoint_id"),
    )


def saved_status(out_dir: str | Path) -> RunStatus:
    """What the run saved in ``out_dir`` is waiting for."""

    return saved_run(out_dir).status


def resume(out_dir: str | Path, context: MigrationContext, action: dict) -> MigrationResult:
    """Carry on a run saved in ``out_dir``: ``{"action": "continue", "add_budget": 3.0}``,
    ``{"action": "finish"}``, or, for a run that finished, ``{"action": "more_rounds", "rounds": 2,
    "add_budget": 1.5, "problems": [<key>, ...]}`` (the problems picked: the rounds work on these
    only; none, the usual order). ``context`` is the run's own (the CLI rebuilds it from the run's
    settings): a context isn't saved with the state.

    A run that paused gets the answer to its pause (``nodes.pause``). A run that was cut off
    mid-step (a crash, a reboot, Ctrl+C) is recovered (``nodes.recover``, reached from ``START``
    with the saved state): the step it was in is done again on a clean footing; ``add_budget``
    raises its budget first, and ``finish`` is refused (it pauses again at its next gate if over
    budget). A finished run is returned as it ended, unless it is given more rounds
    (:func:`check_more_rounds`): its round limit must already be raised in ``context``, and it
    starts again at ``START`` with an ``Extension`` (``nodes.extend_refine``)."""

    from langgraph.types import Command

    if not context.pausable:
        raise ValueError("only a run saved as it went (a pausable context) can be resumed")
    status = saved_status(out_dir)
    if status is RunStatus.NONE:
        raise ValueError(f"no run is saved in {out_dir}")
    if status is RunStatus.PAUSED:
        return _run(out_dir, context, Command(resume=action))
    with checkpoint.saver(out_dir) as saver:
        saved = build_graph(saver).get_state(run_config(context))
    if status is RunStatus.FINISHED:
        if action.get("action") != "more_rounds":
            return _result(saved.values, None)
        state = MigrationState.model_validate(saved.values)
        picked = list(dict.fromkeys(action.get("problems") or []))
        refused = check_more_rounds(state, picked)
        if refused:
            raise ValueError(refused)
        if action.get("add_budget") and context.budget_meter is not None:
            context.budget_meter.add(float(action["add_budget"]))
        return _run(out_dir, context, {"extend": Extension(rounds=int(action["rounds"]), after_round=state.round,
                                                           problems=picked)})
    if action.get("action") == "more_rounds":
        raise ValueError("more rounds are for a run that finished: this one still has its rounds; resume it")
    if action.get("action") == "finish":
        raise ValueError("the run was cut off mid-step, not paused: resume it first (it pauses again at its next "
                         "gate if it is over budget)")
    if action.get("add_budget") and context.budget_meter is not None:
        context.budget_meter.add(float(action["add_budget"]))
    earlier = saved.values.get("recover")
    interrupted = saved.next[0]
    if interrupted == "recover" and earlier is not None:  # the recovery itself was cut off: again
        recovery = earlier
    else:
        recovery = Recovery(interrupted=interrupted)
    return _run(out_dir, context, {"recover": recovery})


def check_more_rounds(state: MigrationState, problems: Iterable[str] = ()) -> str | None:
    """Why the finished run in ``state`` can't be given more rounds; None if it can: it refined,
    its project is there, and the next round has something to work on (an open problem, or one
    set aside that the agent could still work on). ``problems``: the ones the user picked for
    the rounds, each on the run's list, not resolved, and with a cause the agent can change."""

    from t2pbi.refine.problems import rank, retryable

    if state.refine_baseline is None:
        return "the run didn't refine its project, so there are no rounds to add to"
    if state.pbip_path is None or not Path(state.pbip_path).is_file():
        return "the run's project isn't there any more"
    if not rank(state.problems) and not retryable(state.problems):
        return "no problem is left that the agent could work on"
    listed = {p.key: p for p in state.problems}
    for key in problems:
        problem = listed.get(key)
        if problem is None:
            return f"no problem {key!r} is on the run's list"
        if problem.status == "resolved":
            return f"the problem {key!r} is resolved"
        if not problem.actionable:
            return f"the agent can't change the cause of the problem {key!r}"
    return None


def _run(out_dir: str | Path, context: MigrationContext, start: object) -> MigrationResult:
    try:
        if context.pausable:
            with checkpoint.saver(out_dir) as saver:
                final = build_graph(saver).invoke(start, run_config(context), context=context)
        else:
            final = build_graph().invoke(start, run_config(context), context=context)
    finally:
        bridge.close_all()  # a Power BI Desktop the refinement opened, if a node failed before closing it
    interrupts = final.pop("__interrupt__", None) if isinstance(final, dict) else None
    return _result(final, interrupts)


def _result(final: dict, interrupts: object) -> MigrationResult:
    state = MigrationState.model_validate(final)
    if interrupts:
        return MigrationResult(
            pbip_path=Path(state.pbip_path) if state.pbip_path is not None else None,
            model=state.model or PBIModel(name="(not mapped yet)"),
            report=MigrationReport(issues=state.issues),
            paused=dict(interrupts[0].value),  # type: ignore[index]
        )
    assert state.model is not None and (state.pbip_path is not None or state.llm_stopped is not None)
    return MigrationResult(
        pbip_path=Path(state.pbip_path) if state.pbip_path is not None else None,
        model=state.model,
        report=MigrationReport(issues=state.issues),
        errors=_remaining_errors(state),
        stopped=state.llm_stopped,
    )


def _remaining_errors(state: MigrationState) -> list[str]:
    refined = state.refine_baseline is not None
    errors = [
        f"{i.stage} {i.object_name}: {i.message}"
        for i in state.issues
        if i.severity is IssueSeverity.ERROR and not (refined and i.stage in _REMEASURED_STAGES)
    ]
    ended = next((r for r in state.rounds if r.round == state.final_round), None)
    if refined and ended is not None:  # the round the project ends on: its errors are the files'
        left = set(ended.open)
        errors += [f"{p.key}: {p.detail}" for p in state.problems if p.key in left and p.error]
    return errors
