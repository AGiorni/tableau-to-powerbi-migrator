"""The supervisor UI speaks in plain words (2026-12-15): every step of the graph has one."""

from __future__ import annotations

from t2pbi.graph import build_graph
from t2pbi.ui import words


def test_every_graph_step_has_a_plain_name():
    steps = {name for name in build_graph().get_graph().nodes if not name.startswith("__")}
    assert steps <= set(words.STEPS), f"no plain name for: {sorted(steps - set(words.STEPS))}"
    first_pass = {step for _, _, covered in words.FIRST_PASS for step in covered}
    assert first_pass <= steps


def test_where_a_paused_run_goes_has_plain_words():
    from t2pbi.graph import nodes
    from t2pbi.graph.state import MigrationState
    from t2pbi.refine.problems import RoundOutcome

    base = MigrationState(input_path="x", out_dir="y")
    states = [base, base.model_copy(update={"pbip_path": "p"}),
              base.model_copy(update={"pbip_path": "p", "refine_baseline": "c", "rounds": [RoundOutcome(round=0)]}),
              base.model_copy(update={"pbip_path": "p", "refine_baseline": "c", "round": 1, "rounds": [RoundOutcome(round=0)]})]
    for state in states:
        for node in nodes._pause_points(state):
            assert node in words.NEXT


def test_the_severity_legend_covers_the_whole_scale():
    from annotated_types import Ge, Le

    from t2pbi.refine.problems import Problem

    bounds = {type(m): m for m in Problem.model_fields["severity"].metadata}
    scale = range(bounds[Ge].ge, bounds[Le].le + 1)
    assert list(words.SEVERITIES) == [f"S{n}" for n in scale]
