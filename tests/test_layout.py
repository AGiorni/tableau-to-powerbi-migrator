"""The layout checks (refine.layout): visible visuals off the page, of no size, too small for their
type, or covered by another more than in Tableau's arrangement; and their problems."""

from __future__ import annotations

from t2pbi.fidelity.project import Page, Project, Visual
from t2pbi.refine.layout import check_page, check_project, left_key, minimum_size, reference_boxes
from t2pbi.refine.problems import ProblemSource, layout_problems, reconcile


def _visual(name: str, kind: str, box: tuple[float, float, float, float], *, z: int = 0, hidden: bool = False,
            sheet: str | None = None, title: str | None = None) -> Visual:
    return Visual(name=name, visual_type=kind, title=title, sheet=sheet, position=box, z=z, hidden=hidden)


def _page(*visuals: Visual) -> Page:
    return Page("p1", "viz", None, None, list(visuals), width=1450, height=950)


def _checks(page: Page, **kwargs) -> dict[str, int]:
    return {f.key: f.severity for f in check_page(page, **kwargs)}


def test_a_visual_on_the_page_at_a_size_its_type_can_show_passes():
    page = _page(_visual("t", "tableEx", (0, 0, 400, 200), sheet="Survey"),
                 _visual("c", "cardVisual", (500, 0, 120, 60)),
                 _visual("x", "textbox", (700, 0, 10, 10)))  # a textbox has no minimum: the look judges it
    assert check_page(page) == []


def test_a_table_too_short_for_its_rows_is_too_small_and_its_data_sizes_it():
    # hr_attrition's survey tables: 49 px tall, a header and no row (the judge called them missing).
    page = _page(_visual("t", "tableEx", (0, 0, 268, 49), sheet="Job Satisfaction"))

    assert _checks(page) == {"viz::layout: visual 'Job Satisfaction' too-small": 2}
    assert minimum_size(page.visuals[0]) == (80, 32 + 3 * 22)
    assert minimum_size(page.visuals[0], rows=1) == (80, 54)  # one row: header and that row
    assert _checks(_page(_visual("t", "tableEx", (0, 0, 268, 60), sheet="J")), counts={"viz::t": 1}) == {}


def test_a_visual_partly_off_the_page_is_s3_mostly_off_s1_and_hidden_ones_are_never_flagged():
    page = _page(
        _visual("a", "barChart", (1400, 0, 200, 200), sheet="Partly"),  # 75 % outside
        _visual("b", "barChart", (1300, 300, 200, 200), sheet="Edge"),  # 25 % outside
        _visual("c", "barChart", (1449, 0, 3, 200), sheet="Slack", hidden=True),
        _visual("d", "barChart", (-1, -1, 200, 200), sheet="Within slack"),
        _visual("e", "barChart", (2000, 0, 200, 200), sheet="Parked", hidden=True),
    )
    assert _checks(page) == {"viz::layout: visual 'Partly' off-page": 1, "viz::layout: visual 'Edge' off-page": 3}


def test_a_visual_with_no_size_is_s1():
    page = _page(_visual("a", "barChart", (0, 0, 0.4, 200), sheet="Swapped"))
    assert _checks(page) == {"viz::layout: visual 'Swapped' zero-size": 1}


def test_an_overlap_counts_only_beyond_tableaus_own():
    """Floating zones overlap on purpose: what the first pass drew (Tableau's arrangement) is the
    baseline. The covered visual is the lower one in the stacking order."""

    under = _visual("u", "barChart", (0, 0, 400, 300), z=0, sheet="Under")
    over = _visual("o", "barChart", (200, 0, 400, 300), z=1000, sheet="Over")  # covers half of it
    page = _page(under, over)

    assert _checks(page) == {"viz::layout: visual 'Under' overlap 'Over'": 3}
    as_tableau = {"viz::u": (0, 0, 400, 300), "viz::o": (200, 0, 400, 300)}
    assert _checks(page, reference=as_tableau) == {}
    apart = {"viz::u": (0, 0, 400, 300), "viz::o": (500, 0, 400, 300)}
    assert _checks(page, reference=apart) == {"viz::layout: visual 'Under' overlap 'Over'": 3}
    # Swap the stacking: now "Over" is the one covered.
    swapped = _page(under.__class__(**{**under.__dict__, "z": 2000}), over)
    assert set(_checks(swapped)) == {"viz::layout: visual 'Over' overlap 'Under'"}


def test_the_reference_is_the_first_pass_and_the_problems_are_rated_by_code_and_by_the_agent():
    page = _page(_visual("t", "tableEx", (0, 0, 268, 49), sheet="Job Satisfaction"))
    project = Project(pages=[page], measures={})
    assert reference_boxes(project) == {"viz::t": (0, 0, 268, 49)}

    left = {left_key("viz", "Job Satisfaction"): (1, "needs-other-type: a card would show the counts")}
    problems = {p.key: p for p in layout_problems(project, check_project(project), left)}

    hard = problems["viz::layout: visual 'Job Satisfaction' too-small"]
    soft = problems["viz::layout-left: visual 'Job Satisfaction'"]
    assert (hard.source, hard.severity, hard.level, hard.soft) == (ProblemSource.LAYOUT, 2, "visual", False)
    assert (soft.severity, soft.level, soft.soft) == (2, "visual", True)  # S1 is code's: kept to S2-S4


def test_layout_problems_are_measured_like_the_others_and_leftovers_carried_for_pages_not_looked_at():
    page = _page(_visual("t", "tableEx", (0, 0, 268, 49), sheet="J"))
    project = Project(pages=[page], measures={})
    left = {left_key("viz", "J"): (3, "clipped: the last column is cut")}
    first, _ = reconcile([], layout_problems(project, check_project(project), left), ["layout"], round_no=0)

    # The next assessment: the table was made taller; the page wasn't looked at again by the agent.
    fixed = _page(_visual("t", "tableEx", (0, 0, 268, 120), sheet="J"))
    found = layout_problems(Project(pages=[fixed], measures={}), check_project(Project(pages=[fixed], measures={})))
    after, outcome = reconcile(first, found, ["layout"], round_no=1, unmeasured=["viz::layout-left: "])

    assert outcome.resolved == ["viz::layout: visual 'J' too-small"]
    assert {p.key: p.status for p in after}["viz::layout-left: visual 'J'"] == "open"


def test_the_layout_agent_is_told_its_earlier_leftovers_and_the_pages_other_problems():
    """Book1's extra rounds: its leftovers changed their word each look, and it re-filed the
    judge's set-aside problems as its own. Its brief lists both, from the problem list."""

    from t2pbi.graph.nodes import _layout_listed
    from t2pbi.refine.problems import Problem

    def problem(key, source, status="open", detail="d"):
        return Problem(key=key, source=source, level="visual", severity=3, status=status, detail=detail, pages=["viz"])

    problems = [
        problem("viz::layout-left: visual 'Dates'", ProblemSource.LAYOUT, detail="clipped: the end date is cut"),
        problem("viz::layout-left: visual 'Gone'", ProblemSource.LAYOUT, status="resolved"),
        problem("viz::layout: visual 'Dates' too-small", ProblemSource.LAYOUT),  # in the brief as it fails now
        problem("viz::judge: filter 'Order Date' filters", ProblemSource.JUDGE, status="parked",
                detail="Power BI ends on 11/12/2026, Tableau on 30/12/2026"),
        problem("other::judge: page layout", ProblemSource.JUDGE),
    ]

    assert _layout_listed(problems, "viz", left=True) == ["- S3 layout-left: visual 'Dates' (open): clipped: the end date is cut"]
    assert _layout_listed(problems, "viz") == [
        "- S3 judge: filter 'Order Date' filters (set aside): Power BI ends on 11/12/2026, Tableau on 30/12/2026"]

