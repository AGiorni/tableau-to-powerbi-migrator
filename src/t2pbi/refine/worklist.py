"""The refinement agent's work list: what's wrong with each page of the migrated report.

Built by the ``assess`` node from three sources (no hand-written oracle needed):

- ``derived`` — failures of the coverage checks derived from the workbook (fidelity.derived);
- ``validator`` — errors the validators report in a page's files (Microsoft's PBIR validator and
  the reference check against the model). Model (TMDL) errors aren't on a page, so they're
  guarded by the review but not handed to the agent (BACKLOG: model-object items);
- ``report``  — problems the first pass already reported for a page (fields it couldn't place,
  calculations left untranslated);
- ``judge``   — the visual judge's mismatches, screenshot against the Tableau reference (from 4.4,
  when Desktop is running);
- ``data``    — visuals the model engine says have no data to show (fidelity.data, when Desktop
  is running): a blank measure, a visual with no rows;
- ``desktop`` — Power BI Desktop refuses to open the project. Then the project itself is the only
  item (``kind="project"``): without Desktop there is no evidence about the pages, so they are
  assessed once it opens.

One item per page, not per check: fixes on one visual interact (binding Order Date by month also
removes the "unexpected Order Date" failure), so the agent sees a page's problems together. A sheet
hidden in Tableau has no page of its own: its problems go to the dashboard page that shows it,
each naming the visual (``visual 'Sales by Category': fields[Order Date:month]``).
Everything here is plain data, so the work list lives in the graph state.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

from t2pbi.fidelity.project import Project
from t2pbi.fidelity.structural import CheckResult
from t2pbi.mapping.report import IssueSeverity, MigrationIssue


class ProblemSource(str, Enum):
    DERIVED = "derived"
    VALIDATOR = "validator"
    REPORT = "report"
    JUDGE = "judge"
    DATA = "data"
    DESKTOP = "desktop"


# The project as a whole, while Desktop refuses it: its work item's "page", and the check that
# fails, keyed "(project)::opens in Desktop" like any page's check.
PROJECT = "(project)"
OPENS_CHECK = "opens in Desktop"


class Problem(BaseModel):
    source: ProblemSource
    check: str = Field(description="Stable id, e.g. 'fields[Order Date:month]' or 'judge:colour'.")
    detail: str


class WorkItem(BaseModel):
    """Everything wrong with one report page (or with the project, while Desktop refuses it), for
    one agent run."""

    kind: Literal["page", "project"] = "page"
    page: str = Field(description="Report page display name (the Tableau sheet or dashboard name), or '(project)'.")
    problems: list[Problem] = Field(default_factory=list)
    attempts: int = 0
    # Why earlier attempts on this page were rejected; sent back to the agent on a retry.
    feedback: list[str] = Field(default_factory=list)

    @property
    def summary(self) -> str:
        return f"{self.page}: {len(self.problems)} problem(s) — " + "; ".join(p.check for p in self.problems)


class RefineOutcome(BaseModel):
    """What happened to one agent attempt on one page."""

    page: str
    outcome: str = Field(description="accepted | rejected | unchanged | failed")
    commit: str | None = None
    summary: str = Field(default="", description="The agent's own one-line account of its change.")
    reasons: list[str] = Field(default_factory=list, description="Why the review kept or refused it.")


# Report stages whose issues describe a fixable problem on a page.
_PAGE_STAGES = {"visual", "dashboard"}


def build_work_list(
    derived: Iterable[CheckResult],
    issues: Iterable[MigrationIssue],
    project: Project,
    judge_mismatches: dict[str, list[tuple[str, str]]] | None = None,
    validator_errors: dict[str, str] | None = None,
    data_facts: dict[str, str] | None = None,
) -> list[WorkItem]:
    """Group every problem by page; pages with the most problems first."""

    by_page: dict[str, list[Problem]] = {}

    def add(page: str, problem: Problem) -> None:
        problems = by_page.setdefault(page, [])
        if all(p.check != problem.check for p in problems):
            problems.append(problem)

    derived = list(derived)
    for result in derived:
        if not result.passed:
            add(result.page_name, Problem(source=ProblemSource.DERIVED, check=result.page_check, detail=result.detail))

    page_names = {p.display_name for p in project.pages}
    for key, detail in (validator_errors or {}).items():
        page, _, check = key.partition("::")
        if page in page_names:
            add(page, Problem(source=ProblemSource.VALIDATOR, check=check, detail=detail))
    # A sheet hidden in Tableau has no page; its problems belong to the dashboard page it's on.
    shown_on = {r.sheet: r.page for r in derived if r.page}
    for issue in issues:
        if issue.severity is IssueSeverity.INFO:
            continue
        if issue.stage in _PAGE_STAGES and issue.object_name in page_names:
            add(issue.object_name, Problem(source=ProblemSource.REPORT, check=f"report:{issue.stage}", detail=issue.message))
        elif issue.stage in _PAGE_STAGES and shown_on.get(issue.object_name) in page_names:
            add(shown_on[issue.object_name], Problem(
                source=ProblemSource.REPORT,
                check=f"visual '{issue.object_name}': report:{issue.stage}",
                detail=issue.message,
            ))
        elif issue.stage == "expression":
            # An untranslated calculation is a problem on every page that shows it.
            for page in _pages_using_measure(project, issue.object_name):
                add(page, Problem(
                    source=ProblemSource.REPORT,
                    check=f"report:measure[{issue.object_name}]",
                    detail=f"{issue.message} {issue.detail or ''}".strip(),
                ))

    for key, detail in (data_facts or {}).items():
        page, _, check = key.partition("::")
        if page in page_names:
            add(page, Problem(source=ProblemSource.DATA, check=check, detail=detail))

    for page, mismatches in (judge_mismatches or {}).items():
        for criterion, note in mismatches:
            add(page, Problem(source=ProblemSource.JUDGE, check=f"judge:{criterion}", detail=note))

    items = [WorkItem(page=page, problems=problems) for page, problems in by_page.items()]
    return sorted(items, key=lambda item: (-len(item.problems), item.page))


def _pages_using_measure(project: Project, measure: str) -> list[str]:
    pages = []
    for page in project.pages:
        for visual in page.visuals:
            bound = [f for fields in visual.roles.values() for f in fields]
            if any(f.get("Measure", {}).get("Property") == measure for f in bound):
                pages.append(page.display_name)
                break
    return pages


def project_item(why: str) -> WorkItem:
    """The work item while Power BI Desktop refuses the project: make it open."""

    return WorkItem(kind="project", page=PROJECT, problems=[Problem(source=ProblemSource.DESKTOP, check=OPENS_CHECK, detail=why)])
