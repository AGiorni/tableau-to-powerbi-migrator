"""The refinement issue list: everything wrong with the migrated project, ranked by severity.

Every assessment measures the project and turns what each source found into problems
(:func:`findings`). Refinement works in rounds: the agent fixes the most severe problems at once,
everything is measured again, and :func:`reconcile` goes through the whole list to see what was
resolved, what is still open and what is new (DEVLOG 2026-12-07).

**Identity.** A problem's key is the failing check's key, so the same problem is recognized round
after round without guessing: ``"<page>::<check>"``, ``"(model)::<check>"``,
``"(project)::opens in Desktop"``. The judge's findings are keyed by page, element and aspect
(``"<page>::judge: sheet 'Sales' colour"``, ``"<page>::judge: page layout"``; refine.judge), the
element an id from the Tableau workbook, which never changes. The layout stage's by page, visual
(its sheet, else its name) and check (``"<page>::layout: visual 'Sales' too-small"``); what the
layout agent couldn't fix by visual alone (``"<page>::layout-left: visual 'Sales'"``, the aspect in
its note: the agent's word for it changed from look to look).

**Severity** is on the scale the first-pass loop uses: S0 the project doesn't open or validate,
S1 something is missing or empty, S2 it means something else, S3 it behaves or slices
differently, S4 it looks different. Code decides it from the check, except for the judge's
findings: the judge rates them on the same scale, S1 to S4 (the owner's decision, 2026-12-08),
and the layout agent its leftovers, S2 to S4.
Ties go to the problem that reaches more pages: a measure shown on four pages before a title on
one.

**No score.** Rounds aren't scored or compared (the owner's decision, 2026-12-09): each look of
the judge finds differences the last one didn't, mostly ones that were always there, so a round
would look worse for what was only seen late. The project ends on the latest round that opens and
validates (:func:`final_round`).

Everything here is plain data, so the list lives in the graph state.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

from t2pbi.fidelity.project import Project

# Where a failure that isn't on a page is keyed.
PROJECT, MODEL, REPORT = "(project)", "(model)", "(report)"
# The checks named here; the others come from the derived checks (fidelity.structural).
OPENS_CHECK = "opens in Desktop"
VALIDATOR_CHECK = "validator: "
ENGINE_CHECK = f"{VALIDATOR_CHECK}engine: "
REFRESH_CHECK = f"{ENGINE_CHECK}data refresh"
UNTRANSLATED_CHECK = "untranslated: "
JUDGE_CHECK = "judge:"
# The layout stage's: code's layout checks (refine.layout), and what the layout agent couldn't fix
# with layout alone (refine.layout_agent), "<page>::layout-left: visual '<x>'".
LAYOUT_CHECK = "layout: "
LAYOUT_LEFT_CHECK = "layout-left: "

# Severity of a derived check, by its name (the part before "[").
_DERIVED = {
    "page": 1, "visual": 1, "contains": 1, "fields": 1, "slicer": 1,
    "visual-type": 2, "fields:no-extras": 2,
    "sort": 3, "tooltip-page": 3, "hidden": 3, "tooltip-link": 3, "no-own-page": 3,
    "title": 4,
}


class ProblemSource(str, Enum):
    DERIVED = "derived"      # coverage checks derived from the workbook (fidelity.derived)
    VALIDATOR = "validator"  # PBIR, TMDL and reference errors
    ENGINE = "engine"        # Desktop's model engine: broken measures, a refresh that failed
    DATA = "data"            # visuals the engine says show no data (fidelity.data)
    MODEL = "model"          # calculations the first pass left untranslated
    DESKTOP = "desktop"      # Power BI Desktop refuses the project
    JUDGE = "judge"          # the visual judge, screenshot against the Tableau original
    LAYOUT = "layout"        # the layout stage: code's layout checks and the layout agent's leftovers


class Problem(BaseModel):
    """One thing wrong with the project, and its history across rounds."""

    key: str = Field(description='Stable identity: "<page>::<check>", "(model)::<check>", "(project)::<check>".')
    source: ProblemSource
    level: Literal["project", "model", "page", "visual"]
    severity: int = Field(ge=0, le=4)
    detail: str = ""
    pages: list[str] = Field(default_factory=list, description="The pages it affects: its breadth.")
    error: bool = Field(default=False, description="ERROR class: counted as an error left at the end.")
    soft: bool = Field(default=False, description="An LLM's finding (the judge): noisy.")
    actionable: bool = Field(default=True, description="False when the agent can't change its cause.")
    status: Literal["open", "resolved", "parked"] = "open"
    attempts: int = Field(default=0, description="Rounds that targeted it without resolving it.")
    since_round: int = Field(default=0, description="0: found at the start; k: appeared after round k.")
    note: str = Field(default="", description="Why it was parked, or what the agent said when it skipped it.")

    @property
    def check(self) -> str:
        return self.key.split("::", 1)[1]

    @property
    def scope(self) -> str:
        return self.key.split("::", 1)[0]

    @property
    def summary(self) -> str:
        return f"S{self.severity} {self.key}: {self.detail}"


class RoundOutcome(BaseModel):
    """One round of refinement: what it targeted, and what the assessment after it found."""

    round: int
    targets: list[str] = Field(default_factory=list)
    resolved: list[str] = Field(default_factory=list)
    new: list[str] = Field(default_factory=list)
    still_open: list[str] = Field(default_factory=list)
    parked: list[str] = Field(default_factory=list)
    open: list[str] = Field(default_factory=list, description="Every problem not resolved after the round.")
    opened: bool = Field(default=True, description="Whether Desktop opened the project after the round.")
    commit: str | None = None
    summary: str = Field(default="", description="The agent's own account of the round.")
    said: dict[str, tuple[str, str]] = Field(
        default_factory=dict,
        description="The agent's report on each target: key -> (FIXED | TRIED | SKIPPED, what it said).",
    )
    changed: list[str] = Field(default_factory=list, description="The project files the round's commit changed.")


def severity(source: ProblemSource, check: str) -> int:
    """The severity of a failing check (the scale in the module docstring)."""

    if source is ProblemSource.DESKTOP:
        return 0
    if source is ProblemSource.VALIDATOR:
        return 0
    if source in (ProblemSource.ENGINE, ProblemSource.DATA, ProblemSource.MODEL):
        return 1
    if source in (ProblemSource.JUDGE, ProblemSource.LAYOUT):
        return 4  # rated by their source (judge_problems, layout_problems); unrated, it looks different
    name = _visual_check(check).split("[", 1)[0]
    return _DERIVED.get(name, 3)


def findings(
    project: Project,
    *,
    derived: dict[str, str] | None = None,
    validators: dict[str, str] | None = None,
    desktop: dict[str, str] | None = None,
    untranslated: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
) -> list[Problem]:
    """What one assessment found, as problems: each source's failing checks, keyed as the source
    keys them (``"<scope>::<check>" -> detail``). ``desktop`` is what Desktop found: that it
    refuses the project, or its engine's findings (broken measures, a refresh that failed). The
    judge's findings come after, from another node (:func:`judge_problems`)."""

    found: dict[str, Problem] = {}
    for source, failures in (
        (ProblemSource.DERIVED, derived), (ProblemSource.VALIDATOR, validators),
        (ProblemSource.VALIDATOR, desktop), (ProblemSource.MODEL, untranslated),
        (ProblemSource.DATA, data),
    ):
        for key, detail in (failures or {}).items():
            found[key] = _problem(project, source, key, detail)
    return list(found.values())


def judge_key(page: str, element: str, aspect: str) -> str:
    """A judge finding's key: ``"<page>::judge: <element> <aspect>"``. Pages the judge couldn't
    look at again are carried over by the ``"<page>::judge:"`` prefix."""

    return f"{page}::{JUDGE_CHECK} {element} {aspect}"


def judge_problems(project: Project, found: dict[str, tuple[int, str]]) -> list[Problem]:
    """The judge's findings (key -> (severity, note)) as problems, at the severity the judge gave
    them, kept to S1–S4 (S0 is code's: the project doesn't open or validate)."""

    return [_problem(project, ProblemSource.JUDGE, key, note, rated=min(4, max(1, sev)))
            for key, (sev, note) in found.items()]


def layout_problems(project: Project, checks: dict[str, tuple[int, str]],
                    left: dict[str, tuple[int, str]] | None = None) -> list[Problem]:
    """The layout stage's problems: code's layout checks (key -> (severity, detail), rated by
    code), and what the layout agent left, at the severity it gave, kept to S2–S4 (S1 is code's:
    something can't be seen at all)."""

    problems = [_problem(project, ProblemSource.LAYOUT, key, detail, rated=sev) for key, (sev, detail) in checks.items()]
    return problems + [_problem(project, ProblemSource.LAYOUT, key, note, rated=min(4, max(2, sev)))
                       for key, (sev, note) in (left or {}).items()]


def _problem(project: Project, source: ProblemSource, key: str, detail: str, rated: int | None = None) -> Problem:
    """One failing check as a problem; ``rated``: its severity, when its source rated it."""

    scope, _, check = key.partition("::")
    if scope == PROJECT and check == OPENS_CHECK:
        source = ProblemSource.DESKTOP
    elif check.startswith(ENGINE_CHECK):
        source = ProblemSource.ENGINE
    elif check.startswith(VALIDATOR_CHECK):
        source = ProblemSource.VALIDATOR
    if scope == MODEL:
        name = object_name(check)
        pages = pages_using(project, name) if name else []
    elif scope in (PROJECT, REPORT):
        pages = [p.display_name for p in project.pages]
    else:
        pages = [scope]
    sev = severity(source, check) if rated is None else rated
    return Problem(
        key=key, source=source, level=_level(scope, check, source), severity=sev, detail=detail, pages=pages,
        error=sev == 0 or source is ProblemSource.MODEL or (source is ProblemSource.ENGINE and check != REFRESH_CHECK),
        soft=source is ProblemSource.JUDGE or check.startswith(LAYOUT_LEFT_CHECK),
        # A refresh that fails is about the data source or this machine: nothing the agent's
        # measures and visuals can change.
        actionable=check != REFRESH_CHECK,
    )


def rank(problems: Iterable[Problem]) -> list[Problem]:
    """The open problems the agent can work on, most severe first, then the ones that reach more
    pages, then by key (a stable order)."""

    return sorted(
        (p for p in problems if p.status == "open" and p.actionable),
        key=lambda p: (p.severity, -len(p.pages), p.key),
    )


def retryable(problems: Iterable[Problem]) -> list[Problem]:
    """The problems set aside that the agent could still work on, in :func:`rank`'s order: what
    the extra rounds of a run that had finished retry once no open one is left (the owner's
    decision, 2026-12-15)."""

    return sorted(
        (p for p in problems if p.status == "parked" and p.actionable),
        key=lambda p: (p.severity, -len(p.pages), p.key),
    )


def reconcile(
    previous: list[Problem],
    found: list[Problem],
    measured: Iterable[str],
    *,
    round_no: int,
    targets: Iterable[str] = (),
    skipped: dict[str, str] | None = None,
    max_attempts: int = 2,
    unmeasured: Iterable[str] = (),
) -> tuple[list[Problem], RoundOutcome]:
    """Go through the whole list again with what the latest assessment ``found``.

    Only what it could measure decides anything: a problem from a source it couldn't ``measure``
    (the judge and data facts while Desktop refuses the project), or whose key starts with one of
    the ``unmeasured`` prefixes (a page the judge couldn't look at again), is carried over as it
    was. Of the
    rest, a problem no longer found is resolved; one still found is open, and counts an attempt
    when the round targeted it; one found for the first time is new. A problem targeted
    ``max_attempts`` times without being resolved, or that the agent skipped with a reason, is
    parked, so later rounds reach other problems. A resolved problem found again is open again.
    """

    measured = set(measured)
    ordered = list(targets)  # most severe first: the agent's report numbers them so
    targets = set(ordered)
    skipped = skipped or {}
    now = {p.key: p for p in found}
    seen = {p.key for p in previous}
    outcome = RoundOutcome(round=round_no, targets=ordered)
    result: list[Problem] = []

    unmeasured = tuple(unmeasured)
    for old in previous:
        if old.source.value not in measured or (unmeasured and old.key.startswith(unmeasured)):
            result.append(old)
            continue
        fresh = now.get(old.key)
        if fresh is None:
            if old.status != "resolved":
                outcome.resolved.append(old.key)
            result.append(old.model_copy(update={"status": "resolved"}))
            continue
        if old.status == "resolved":  # it came back
            result.append(fresh.model_copy(update={"since_round": round_no, "note": f"came back after round {round_no}"}))
            outcome.new.append(old.key)
            continue
        attempts = old.attempts + (1 if old.key in targets else 0)
        update: dict = {"attempts": attempts, "since_round": old.since_round, "note": old.note, "status": old.status}
        if old.status == "open" and old.key in skipped:
            update |= {"status": "parked", "note": f"skipped: {skipped[old.key]}"}
        elif old.status == "open" and attempts >= max_attempts:
            update |= {"status": "parked", "note": f"not resolved in {attempts} rounds"}
        problem = fresh.model_copy(update=update)
        if problem.status == "parked" and old.status != "parked":
            outcome.parked.append(old.key)
        elif problem.status == "open" and old.key in targets:
            outcome.still_open.append(old.key)
        result.append(problem)

    for key, fresh in now.items():
        if key not in seen:
            result.append(fresh.model_copy(update={"since_round": round_no}))
            if round_no:
                outcome.new.append(key)
    outcome.open = [p.key for p in result if p.status != "resolved"]
    return result, outcome


def final_round(rounds: list[RoundOutcome], problems: Iterable[Problem]) -> RoundOutcome | None:
    """The round the project ends on: the latest, as each round is taken to improve the build
    (the owner's decision, 2026-12-09), as long as it opens and validates: the latest round
    Desktop opened with no S0 problem open after it (a validator error, Desktop refusing it). A
    project that opens beats a broken one. If no round qualifies, the latest round."""

    if not rounds:
        return None
    blocking = {p.key for p in problems if p.severity == 0}
    sound = [r for r in rounds if r.opened and not blocking.intersection(r.open)]
    return sound[-1] if sound else rounds[-1]


def pages_using(project: Project, name: str) -> list[str]:
    """The pages with a visual bound to the measure or column ``name`` (a column also when
    aggregated, as in a Sum of it)."""

    def names(field: dict) -> set[str]:
        inner = field.get("Aggregation", {}).get("Expression", field)
        return {part.get("Property") for part in (field.get("Measure", {}), inner.get("Column", {}))} - {None}

    return [
        page.display_name for page in project.pages
        if any(name in names(f) for visual in page.visuals for fields in visual.roles.values() for f in fields)
    ]


def _level(scope: str, check: str, source: ProblemSource) -> str:
    if scope in (PROJECT, REPORT):
        return "project"
    if scope == MODEL:
        return "model"
    if source is ProblemSource.DATA or check.startswith("visual '"):
        return "visual"
    if source is ProblemSource.LAYOUT and check.startswith((f"{LAYOUT_CHECK}visual '", f"{LAYOUT_LEFT_CHECK}visual '")):
        return "visual"
    if source is ProblemSource.JUDGE and not check.startswith(f"{JUDGE_CHECK} page "):
        return "visual"  # about one element of the page (judge_key)
    return "page"


def _visual_check(check: str) -> str:
    """A derived check about a sheet shown on a dashboard, without its visual: "visual 'Sales by
    Category': fields[Sales:sum]" -> "fields[Sales:sum]"."""

    if check.startswith("visual '") and "': " in check:
        return check.split("': ", 1)[1]
    return check


def object_name(check: str) -> str | None:
    """The model object a check names at its end: "untranslated: measure 'profit ratio'" ->
    "profit ratio"; "untranslated: column 'Orders'[Order Month]" -> "Order Month"."""

    if check.endswith("]") and "'[" in check:
        return check.rsplit("[", 1)[1][:-1]
    if check.endswith("'") and " '" in check:
        return check.rsplit(" '", 1)[1][:-1]
    return None
