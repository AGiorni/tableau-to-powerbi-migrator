"""The refinement issue list: severity, ranking, reconciling the list after a round, the round the
project ends on, and the untranslated check."""

from __future__ import annotations

from t2pbi.fidelity.project import Page, Project, Visual
from t2pbi.refine.model_files import ModelFiles
from t2pbi.refine.problems import (
    Problem,
    ProblemSource,
    RoundOutcome,
    final_round,
    findings,
    judge_key,
    judge_problems,
    rank,
    reconcile,
    severity,
)
from t2pbi.refine.review import untranslated_failures

_RATIO = {"Measure": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "profit ratio"}}
_SALES = {"Aggregation": {"Expression": {"Column": {"Expression": {"SourceRef": {"Entity": "Orders"}}, "Property": "Sales"}},
                          "Function": 0}}
PROJECT = Project(
    pages=[
        Page(name="a", display_name="Map", page_type=None, visibility=None,
             visuals=[Visual(name="v", visual_type="azureMap", title=None, roles={"Size": [_RATIO]})]),
        Page(name="b", display_name="Trend", page_type=None, visibility=None,
             visuals=[Visual(name="w", visual_type="lineChart", title=None, roles={"Y": [_RATIO, _SALES]})]),
        Page(name="c", display_name="KPIs", page_type=None, visibility=None, visuals=[]),
    ],
    measures={},
)


def test_severity_follows_the_scale_from_not_opening_to_looking_different():
    S = ProblemSource
    assert severity(S.DESKTOP, "opens in Desktop") == 0
    assert severity(S.VALIDATOR, "validator: visual 'v': PBIR_ROLE unknown role") == 0
    assert severity(S.ENGINE, "validator: engine: measure 'x'") == 1
    assert severity(S.MODEL, "untranslated: measure 'x'") == 1
    assert severity(S.DATA, "data: visual 'v' rows") == 1
    assert severity(S.DERIVED, "fields[Sales:sum]") == 1
    assert severity(S.DERIVED, "visual 'Sales by Category': fields[Sales:sum]") == 1  # a sheet on a dashboard
    assert severity(S.DERIVED, "visual-type") == 2
    assert severity(S.DERIVED, "fields:no-extras") == 2
    assert severity(S.DERIVED, "sort") == 3
    assert severity(S.DERIVED, "tooltip-link[Map]") == 3
    assert severity(S.DERIVED, "title") == 4


def test_the_judge_rates_its_own_findings_from_s1_to_s4():
    """The owner's decision (2026-12-08): the judge gives each finding its severity on the same
    scale; S0 stays code's (the project doesn't open or validate)."""

    page, element = judge_key("Trend", "page", "colour"), judge_key("Overview", "sheet 'Sales'", "title")
    assert (page, element) == ("Trend::judge: page colour", "Overview::judge: sheet 'Sales' title")
    rated = {p.key: p for p in judge_problems(PROJECT, {page: (0, "no colour split"), element: (9, "no title")})}
    assert (rated[page].severity, rated[page].level, rated[page].soft) == (1, "page", True)
    assert (rated[element].severity, rated[element].level) == (4, "visual")  # about one element of the page
    assert rated[element].pages == ["Overview"] and not rated[element].error


COLOUR = "Trend::judge: page colour"


def _found() -> list[Problem]:
    return findings(
        PROJECT,
        derived={"Trend::title": "got 'Trend'", "Trend::fields[Order Date:month]": "bound: ['Order Date']",
                 "KPIs::visual 'Totals': sort": "no sort"},
        validators={"Map::validator: visual 'v': PBIR_ROLE": "unknown role"},
        desktop={"(model)::validator: engine: measure 'profit ratio'": "Column 'Proffit' cannot be found",
                 "(model)::validator: engine: data refresh": "the data didn't load"},
        untranslated={"(model)::untranslated: column 'Orders'[Margin]": "still BLANK()"},
        data={"Map::data: visual 'v' value[profit ratio]": "no data"},
    ) + judge_problems(PROJECT, {COLOUR: (2, "no colour split")})


def test_findings_place_each_problem_with_its_level_breadth_and_class():
    found = {p.key: p for p in _found()}

    ratio = found["(model)::validator: engine: measure 'profit ratio'"]
    assert (ratio.source, ratio.level, ratio.severity, ratio.error) == (ProblemSource.ENGINE, "model", 1, True)
    assert ratio.pages == ["Map", "Trend"]  # where the measure is shown: its breadth
    refresh = found["(model)::validator: engine: data refresh"]
    assert not refresh.actionable and not refresh.error  # the source, or this machine: not the agent's
    assert found["(model)::untranslated: column 'Orders'[Margin]"].error
    assert found["Map::validator: visual 'v': PBIR_ROLE"].severity == 0
    assert found["Map::data: visual 'v' value[profit ratio]"].level == "visual"
    assert found["KPIs::visual 'Totals': sort"].level == "visual"
    assert found["Trend::title"].level == "page" and found["Trend::title"].pages == ["Trend"]
    assert found[COLOUR].soft


def test_the_round_takes_the_most_severe_first_then_the_widest():
    ranked = [p.key for p in rank(_found())]

    assert ranked == [
        "Map::validator: visual 'v': PBIR_ROLE",                     # S0
        "(model)::validator: engine: measure 'profit ratio'",       # S1, on 2 pages
        "Map::data: visual 'v' value[profit ratio]",                # S1, on 1 page
        "Trend::fields[Order Date:month]",
        "(model)::untranslated: column 'Orders'[Margin]",           # S1, on no page: nothing shows it yet
        COLOUR,                                      # S2
        "KPIs::visual 'Totals': sort",                              # S3
        "Trend::title",                                             # S4
    ]  # the refresh failure isn't the agent's to fix


ALL = {"derived", "validator", "engine", "model", "data", "desktop", "judge"}


def test_reconciling_goes_through_the_whole_list():
    start, _ = reconcile([], _found(), ALL, round_no=0)
    targets = ["(model)::validator: engine: measure 'profit ratio'", "Trend::title", COLOUR]
    after = [p for p in _found() if p.key not in {
        "(model)::validator: engine: measure 'profit ratio'",  # fixed
        "Map::data: visual 'v' value[profit ratio]",           # fixed with it: the same cause
    }]
    after += findings(PROJECT, derived={"Map::sort": "no sort"})  # a regression

    problems, outcome = reconcile(start, after, ALL, round_no=1, targets=targets,
                                  skipped={COLOUR: "the palette is the theme's"})

    status = {p.key: (p.status, p.attempts, p.since_round) for p in problems}
    assert status["(model)::validator: engine: measure 'profit ratio'"] == ("resolved", 0, 0)
    assert status["Map::data: visual 'v' value[profit ratio]"] == ("resolved", 0, 0)
    assert status["Trend::title"] == ("open", 1, 0)
    assert status[COLOUR][0] == "parked"
    assert status["Map::sort"] == ("open", 0, 1)
    assert sorted(outcome.resolved) == ["(model)::validator: engine: measure 'profit ratio'",
                                        "Map::data: visual 'v' value[profit ratio]"]
    assert outcome.new == ["Map::sort"] and outcome.still_open == ["Trend::title"]
    assert outcome.parked == [COLOUR]
    assert set(outcome.open) == {p.key for p in problems if p.status != "resolved"}


def test_a_problem_targeted_twice_without_success_is_parked():
    problems, _ = reconcile([], _found(), ALL, round_no=0)
    for n in (1, 2):
        problems, outcome = reconcile(problems, _found(), ALL, round_no=n, targets=["Trend::title"])
    title = next(p for p in problems if p.key == "Trend::title")
    assert (title.status, title.attempts, title.note) == ("parked", 2, "not resolved in 2 rounds")
    assert outcome.parked == ["Trend::title"]
    assert "Trend::title" not in [p.key for p in rank(problems)]


def test_what_wasnt_measured_this_time_is_carried_over_not_resolved():
    """While Desktop refuses the project, neither its engine nor the data nor the judge can be
    measured: their problems stay as they were."""

    problems, _ = reconcile([], _found(), ALL, round_no=0)
    file_based = findings(PROJECT, desktop={"(project)::opens in Desktop": "circular dependency"},
                          derived={"Trend::title": "got 'Trend'"})

    after, outcome = reconcile(problems, file_based, {"derived", "validator", "model", "desktop"}, round_no=1)

    status = {p.key: p.status for p in after}
    assert status["(model)::validator: engine: measure 'profit ratio'"] == "open"
    assert status["Map::data: visual 'v' value[profit ratio]"] == "open"
    assert status[COLOUR] == "open"
    assert status["Trend::fields[Order Date:month]"] == "resolved"  # a derived check: measured
    assert outcome.new == ["(project)::opens in Desktop"]


def test_a_page_the_judge_couldnt_look_at_again_keeps_its_problems_as_they_were():
    """A page due to be judged again whose picture never came out done isn't measured: a fix
    tried on it isn't counted as a failed attempt, nor taken as resolved."""

    problems, _ = reconcile([], _found(), ALL, round_no=0)
    without_judge = [p for p in _found() if p.source is not ProblemSource.JUDGE]

    for n in (1, 2):  # targeted twice, never measured: still open, with no attempts counted
        problems, outcome = reconcile(problems, without_judge, ALL, round_no=n, targets=[COLOUR],
                                      unmeasured=["Trend::judge:"])
        colour = next(p for p in problems if p.key == COLOUR)
        assert (colour.status, colour.attempts) == ("open", 0)
        assert COLOUR not in outcome.resolved + outcome.still_open + outcome.parked

    problems, outcome = reconcile(problems, without_judge, ALL, round_no=3)  # judged now, and gone
    assert outcome.resolved == [COLOUR]


def test_a_resolved_problem_that_comes_back_is_open_again():
    problems, _ = reconcile([], _found(), ALL, round_no=0)
    without_title = [p for p in _found() if p.key != "Trend::title"]
    problems, _ = reconcile(problems, without_title, ALL, round_no=1)
    problems, outcome = reconcile(problems, _found(), ALL, round_no=2)

    title = next(p for p in problems if p.key == "Trend::title")
    assert (title.status, title.since_round) == ("open", 2) and outcome.new == ["Trend::title"]


def test_the_run_ends_on_the_latest_round_that_opens_and_validates():
    """Rounds aren't scored (the owner's decision, 2026-12-09): the project ends on the latest
    round, unless Desktop refuses it or a validator fails on it (an S0 open after it)."""

    broken = "Map::validator: visual 'v': PBIR_ROLE"
    problems = findings(PROJECT, validators={broken: "unknown role"}, derived={"Trend::title": "got 'Trend'"})
    rounds = [
        RoundOutcome(round=0, open=["Trend::title"]),
        RoundOutcome(round=1, open=["Trend::title"]),  # many more problems found: still the latest so far
        RoundOutcome(round=2, open=[], opened=False),  # Desktop refuses it
        RoundOutcome(round=3, open=[broken]),  # a validator fails on it
    ]

    assert final_round(rounds[:2], problems).round == 1
    assert final_round(rounds, problems).round == 1
    assert final_round(rounds[2:], problems).round == 3  # none opens and validates: the latest
    assert final_round([], problems) is None


def test_an_untranslated_calculation_is_fixed_by_dax_of_its_own(tmp_path):
    from t2pbi.graph.pipeline import migrate
    from t2pbi.graph.state import MigrationContext
    from t2pbi.llm import NoAnswerChat

    migrate("samples/Book1/Book1.twb", tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))
    left = {"Orders::profit ratio": "measure", "Orders::Order Profitable?": "column", "Orders::Profit per order": "measure"}

    before = untranslated_failures(left, tmp_path)
    assert before["(model)::untranslated: measure 'profit ratio'"] == "still BLANK(); Tableau computes: sum([Profit])/sum([Sales])"
    assert "(model)::untranslated: column 'Orders'[Order Profitable?]" in before

    model = ModelFiles(tmp_path)
    model.write_object("Orders", "measure 'profit ratio' = DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))")
    model.write_object("Orders", "measure 'Profit per order' = 0")  # a constant translates nothing
    model.delete_object("Orders", "Order Profitable?")  # neither does deleting it

    after = untranslated_failures(left, tmp_path)
    assert "(model)::untranslated: measure 'profit ratio'" not in after
    assert after["(model)::untranslated: measure 'Profit per order'"].startswith("still 0")
    assert after["(model)::untranslated: column 'Orders'[Order Profitable?]"] == "deleted, not translated"
