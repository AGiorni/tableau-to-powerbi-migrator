"""The problem ledger (refine.ledger): where each problem is and what became of it."""

from __future__ import annotations

import csv
import json

from t2pbi.refine.ledger import ledger, write_ledger
from t2pbi.refine.problems import Problem, ProblemSource, RoundOutcome

S = ProblemSource


def _p(key: str, source: ProblemSource, severity: int, level: str = "page", **more) -> Problem:
    return Problem(key=key, source=source, level=level, severity=severity, pages=[key.split("::")[0]], **more)


MEASURE = "(model)::untranslated: measure 'Profit Ratio'"
COLOUR = "Overview::judge: sheet 'Sales' colour"
TITLE = "Overview::visual 'Sales': title"
REFRESH = "(model)::validator: engine: data refresh"

PROBLEMS = [
    _p(MEASURE, S.MODEL, 1, "model", status="resolved"),
    _p(COLOUR, S.JUDGE, 2, "visual", soft=True, status="parked", attempts=2, note="not resolved in 2 rounds"),
    _p(TITLE, S.DERIVED, 4, "visual", status="resolved", since_round=1),
    _p(REFRESH, S.ENGINE, 1, "model", actionable=False, detail="the data didn't load"),
]
ROUNDS = [
    RoundOutcome(round=0, open=[MEASURE, COLOUR, REFRESH]),
    RoundOutcome(round=1, targets=[MEASURE, COLOUR], resolved=[MEASURE], new=[TITLE], commit="a1", summary="translated",
                 said={MEASURE: ("FIXED", "DIVIDE(SUM(Profit), SUM(Sales))"), COLOUR: ("TRIED", "set a palette")},
                 changed=["x.SemanticModel/definition/tables/Orders.tmdl"]),
    RoundOutcome(round=2, targets=[COLOUR, TITLE], resolved=[TITLE], commit="b2", summary="titles",
                 said={COLOUR: ("TRIED", "the legend needs a Series field")}, changed=["x.Report/a/visual.json"]),
]


def test_each_problem_says_where_it_is_and_what_became_of_it():
    rows = {r["key"]: r for r in ledger(PROBLEMS, ROUNDS)}

    measure = rows[MEASURE]
    assert (measure["level"], measure["element"], measure["status"], measure["resolved_in_round"]) == (
        "model", "'Profit Ratio'", "resolved", 1)
    assert measure["how_addressed"] == "DIVIDE(SUM(Profit), SUM(Sales))"  # the agent's own words
    assert measure["files_changed"] == ["x.SemanticModel/definition/tables/Orders.tmdl"] and measure["commit"] == "a1"

    colour = rows[COLOUR]
    assert (colour["page"], colour["element"], colour["judge"], colour["status"]) == ("Overview", "sheet 'Sales'", True,
                                                                                       "set aside")
    assert colour["targeted_in_rounds"] == [1, 2] and colour["attempts"] == 2
    assert colour["agent_said"] == ["round 1: TRIED: set a palette", "round 2: TRIED: the legend needs a Series field"]
    assert colour["why_not_resolved"].startswith("set aside: not resolved in 2 rounds")

    title = rows[TITLE]  # resolved by a round that didn't target it by name
    assert (title["element"], title["found_in_round"], title["resolved_in_round"]) == ("visual 'Sales'", 1, 2)
    assert "didn't report as fixing it" in title["how_addressed"]

    assert "the agent can't change its cause" in rows[REFRESH]["why_not_resolved"]
    assert [r["key"] for r in ledger(PROBLEMS, ROUNDS)] == [MEASURE, REFRESH, COLOUR, TITLE]  # by severity, then key


def test_a_problem_that_came_back_isnt_resolved():
    back = [_p(TITLE, S.DERIVED, 4, "visual", status="open")]
    rounds = [RoundOutcome(round=0), RoundOutcome(round=1, resolved=[TITLE]), RoundOutcome(round=2, new=[TITLE])]

    row = ledger(back, rounds)[0]

    assert row["came_back_in_rounds"] == [2] and row["resolved_in_round"] is None and row["status"] == "open"


def test_the_ledger_is_written_as_json_and_csv(tmp_path):
    rows = ledger(PROBLEMS, ROUNDS)

    write_ledger(rows, tmp_path / "problems.json", tmp_path / "problems.csv")

    assert json.loads((tmp_path / "problems.json").read_text(encoding="utf-8")) == rows
    with (tmp_path / "problems.csv").open(encoding="utf-8-sig") as f:
        read = list(csv.DictReader(f))
    assert len(read) == 4 and read[2]["targeted_in_rounds"] == "1; 2"  # COLOUR: lists joined


def test_a_layout_problem_names_its_visual_and_isnt_the_judges():
    rows = ledger([
        Problem(key="viz::layout: visual 'Job Satisfaction' overlap 'Age Group'", source=ProblemSource.LAYOUT,
                level="visual", severity=3, pages=["viz"]),
        Problem(key="viz::layout-left: visual 'Job Satisfaction'", source=ProblemSource.LAYOUT,
                level="visual", severity=2, pages=["viz"], soft=True),
        # A leftover keyed before 2026-12-15, its aspect in the key: a saved run still has them.
        Problem(key="viz::layout-left: visual 'Job Satisfaction' needs-other-type", source=ProblemSource.LAYOUT,
                level="visual", severity=2, pages=["viz"], soft=True),
    ], [])

    assert [(r["element"], r["source"], r["judge"]) for r in rows] == [("visual 'Job Satisfaction'", "layout", False)] * 3
