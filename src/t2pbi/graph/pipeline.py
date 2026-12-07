"""The migration graph: the one and only way a migration runs.

[route] marks a conditional edge and the label its router returns::

    START
      -> ingest
           [packaged_data]      -> unpack_extracts -> map_model
           [source_connections] -> map_model
           [translate]            -> translate_expressions -> validate_expressions
                                                                 [repair] -> translate_expressions
                                                                 [done]   -> map_visuals
           [nothing_to_translate] -> map_visuals
      -> map_visuals -> assemble
           [validate] -> validate_tmdl -> validate_pbir
                            [desktop] -> open_desktop
                                           [refine] -> prepare_workspace -> assess
                                           [done]   -> close_desktop -> END
                            [skip]    -> END
           [skip]     -> END
    assess
      [work] -> pick_item -> fix_item
                               [sync]   -> sync_desktop
                               [review] -> review_item
                            review_item
                               [sync]     -> sync_desktop
                               [reassess] -> assess   (a change made the project open)
                               [work]     -> pick_item
                               [done]     -> finalize_refine
                            sync_desktop
                               [review] -> review_item
                               [work]   -> pick_item
                               [done]   -> finalize_refine
      [done] -> finalize_refine -> END

Every run proves the project opens in Power BI Desktop (``open_desktop``): a project the
validators pass can still be one Desktop won't load. The ``skip`` routes are for tests and
offline scoring only; the CLI always validates and always opens Desktop.

Refinement (``--refine``): ``assess`` builds the work list (one item per page; while Desktop
refuses the project, the project is the only item, and ``assess`` runs again once a change makes
it open); the loop gives each item to the agent (``fix_item``), and ``review_item`` keeps its change as a git commit or
reverts it, with one retry per page. The agent proposes; deterministic nodes give it work and
decide what's kept. Power BI Desktop reloads a changed report from disk but never a changed
model, so when the agent changed the model (before its review), a change was reverted (after
it), or a reload failed, ``sync_desktop`` reopens Desktop on the project as it is on disk. A
review never decides without a Desktop given the files, and a change Desktop refuses fails the
"opens in Desktop" check, so it is never kept.

New stages are new nodes; new decisions are new conditional edges. Keep loops and gates in the
graph, not inside nodes, so they stay visible (``build_graph().get_graph().draw_mermaid()``) and
checkpointable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from t2pbi.desktop import bridge
from t2pbi.graph import nodes
from t2pbi.graph.state import MigrationContext, MigrationState
from t2pbi.ir.powerbi_ir import PBIModel
from t2pbi.mapping.report import IssueSeverity, MigrationReport
from t2pbi.refine.review import OPENS, VALIDATOR_CHECK

# Report stages whose first-pass errors refinement re-measures: the validators, and Desktop (does
# it open the project, which measures its engine finds broken).
_REMEASURED_STAGES = {"tmdl", "pbir", "desktop"}


@dataclass
class MigrationResult:
    """Typed view of the graph's final state, for callers that just want the outcome."""

    pbip_path: Path
    model: PBIModel
    report: MigrationReport
    # Errors still in the project when the run ended: ERROR issues, except that after refinement
    # the validators' first-pass errors are replaced by what they report on the final files (the
    # agent may have fixed some). Empty = a clean migration; the CLI exits 1 otherwise.
    errors: list[str] = field(default_factory=list)


MigrationGraph = CompiledStateGraph[MigrationState, MigrationContext, MigrationState, MigrationState]


def build_graph() -> MigrationGraph:
    """Build and compile the migration graph."""

    graph = StateGraph(MigrationState, context_schema=MigrationContext)

    graph.add_node("ingest", nodes.ingest)
    graph.add_node("unpack_extracts", nodes.unpack_extracts)
    graph.add_node("map_model", nodes.map_model)
    graph.add_node("translate_expressions", nodes.translate_expressions)
    graph.add_node("validate_expressions", nodes.validate_expressions)
    graph.add_node("map_visuals", nodes.map_visuals)
    graph.add_node("assemble", nodes.assemble)
    graph.add_node("validate_tmdl", nodes.validate_tmdl)
    graph.add_node("validate_pbir", nodes.validate_pbir)
    graph.add_node("open_desktop", nodes.open_desktop)
    graph.add_node("close_desktop", nodes.close_desktop)
    graph.add_node("prepare_workspace", nodes.prepare_workspace)
    graph.add_node("assess", nodes.assess)
    graph.add_node("pick_item", nodes.pick_item)
    graph.add_node("fix_item", nodes.fix_item)
    graph.add_node("review_item", nodes.review_item)
    graph.add_node("sync_desktop", nodes.sync_desktop)
    graph.add_node("finalize_refine", nodes.finalize_refine)

    graph.add_edge(START, "ingest")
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
        {"repair": "translate_expressions", "done": "map_visuals"},
    )
    graph.add_edge("map_visuals", "assemble")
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
        {"refine": "prepare_workspace", "done": "close_desktop"},
    )
    graph.add_edge("close_desktop", END)
    graph.add_edge("prepare_workspace", "assess")
    work_routes = {"work": "pick_item", "done": "finalize_refine"}
    graph.add_conditional_edges("assess", nodes.route_work, work_routes)
    graph.add_edge("pick_item", "fix_item")
    graph.add_conditional_edges("fix_item", nodes.route_after_fix, {"sync": "sync_desktop", "review": "review_item"})
    graph.add_conditional_edges(
        "review_item", nodes.route_after_review, {"sync": "sync_desktop", "reassess": "assess", **work_routes}
    )
    graph.add_conditional_edges("sync_desktop", nodes.route_after_sync, {"review": "review_item", **work_routes})
    graph.add_edge("finalize_refine", END)

    return graph.compile()


def recursion_limit(context: MigrationContext) -> int:
    """Graph steps one run may take: the straight path, two per expression pass, per agent run
    three plus two Desktop reopenings (before its review, and after a revert) and one more review
    (after a reload that failed), and once, assessing again when the project opens."""

    return 32 + 2 * context.max_translation_attempts + 6 * context.max_refine_items


def migrate(
    input_path: str | Path,
    out_dir: str | Path,
    context: MigrationContext,
) -> MigrationResult:
    """Invoke the migration graph on one workbook and return its typed result. The context's
    chat model is required (``ingest`` refuses a run without one)."""

    try:
        final = build_graph().invoke(
            MigrationState(input_path=str(input_path), out_dir=str(out_dir)),
            {"recursion_limit": recursion_limit(context), "callbacks": list(context.callbacks)},
            context=context,
        )
    finally:
        bridge.close_all()  # a Power BI Desktop the refinement opened, if a node failed before closing it
    state = MigrationState.model_validate(final)
    assert state.pbip_path is not None and state.model is not None
    return MigrationResult(
        pbip_path=Path(state.pbip_path),
        model=state.model,
        report=MigrationReport(issues=state.issues),
        errors=_remaining_errors(state),
    )


def _remaining_errors(state: MigrationState) -> list[str]:
    refined = state.refine_baseline is not None
    errors = [
        f"{i.stage} {i.object_name}: {i.message}"
        for i in state.issues
        if i.severity is IssueSeverity.ERROR and not (refined and i.stage in _REMEASURED_STAGES)
    ]
    if refined:  # failing_checks is current after every review: these are the final files' errors
        errors += [
            key for key in state.failing_checks
            if key == OPENS or key.split("::", 1)[-1].startswith(VALIDATOR_CHECK)
        ]
    return errors
