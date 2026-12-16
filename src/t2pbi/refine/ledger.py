"""The problem ledger: every problem a run found, where it is, and what became of it.

One row per problem on the list (refine.problems): where it is (level, page, element), what it
is (source, severity, the latest description), when it was found, its status at the end, the
rounds that targeted it and what the agent said each time, the round that resolved it and how
(the agent's words, the files that round changed, its commit), whether it came back, and why it
is still open or set aside. It shows what kind of problems the pipeline detects and how
effectively it fixes them. Plain functions over the run's ``problems`` and ``rounds``.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from t2pbi.refine.problems import (
    JUDGE_CHECK,
    LAYOUT_CHECK,
    LAYOUT_LEFT_CHECK,
    Problem,
    ProblemSource,
    RoundOutcome,
    object_name,
)

COLUMNS = [
    "key", "level", "page", "element", "source", "severity", "judge", "description", "found_in_round",
    "status", "resolved_in_round", "came_back_in_rounds", "targeted_in_rounds", "attempts", "agent_said",
    "how_addressed", "files_changed", "commit", "why_not_resolved", "agent_can_fix",
]


def ledger(problems: list[Problem], rounds: list[RoundOutcome]) -> list[dict]:
    """The rows, most severe first, then by key."""

    ordered = sorted(rounds, key=lambda r: r.round)
    rows = []
    for problem in sorted(problems, key=lambda p: (p.severity, p.key)):
        key = problem.key
        targeted = [r.round for r in ordered if key in r.targets]
        resolved, came_back, was_resolved = None, [], False
        for r in ordered:
            if key in r.resolved:
                resolved, was_resolved = r.round, True
            elif key in r.new and was_resolved:
                came_back.append(r.round)
                resolved, was_resolved = None, False
        said = [f"round {r.round}: {r.said[key][0]}" + (f": {r.said[key][1]}" if r.said[key][1] else "")
                for r in ordered if key in r.said]
        resolving = next((r for r in ordered if r.round == resolved), None) if problem.status == "resolved" else None
        rows.append({
            "key": key,
            "level": problem.level,
            "page": problem.scope if problem.level in ("page", "visual") else ", ".join(problem.pages),
            "element": element(problem),
            "source": problem.source.value,
            "severity": f"S{problem.severity}",
            "judge": problem.source is ProblemSource.JUDGE,
            "description": problem.detail,
            "found_in_round": problem.since_round,
            "status": {"parked": "set aside"}.get(problem.status, problem.status),
            "resolved_in_round": resolving.round if resolving else None,
            "came_back_in_rounds": came_back,
            "targeted_in_rounds": targeted,
            "attempts": problem.attempts,
            "agent_said": said,
            "how_addressed": _how(key, resolving),
            "files_changed": resolving.changed if resolving else [],
            "commit": resolving.commit if resolving else None,
            "why_not_resolved": _why_open(problem, ordered),
            "agent_can_fix": problem.actionable,
        })
    return rows


def element(problem: Problem) -> str:
    """The part of the page or model a problem is about: a visual, a sheet or filter card the judge
    named, a model object; empty for the page or the project as a whole."""

    check = problem.check
    if check.startswith(f"{JUDGE_CHECK} "):
        named = check.removeprefix(f"{JUDGE_CHECK} ").rsplit(" ", 1)[0]
        return "" if named == "page" else named
    if check.startswith("visual '") and "': " in check:
        return check.split("': ", 1)[0] + "'"
    if check.startswith(f"{LAYOUT_LEFT_CHECK}visual '"):  # "layout-left: visual 'x'" (an aspect followed until 15 Dec)
        rest = check.removeprefix(f"{LAYOUT_LEFT_CHECK}visual '")
        return "visual '" + (rest[:-1] if rest.endswith("'") else rest.rsplit("' ", 1)[0]) + "'"
    if check.startswith(f"{LAYOUT_CHECK}visual '"):  # "layout: visual 'x' too-small", "... overlap 'y'"
        return "visual '" + check.removeprefix(f"{LAYOUT_CHECK}visual '").rsplit("' ", 1)[0] + "'"
    if check.startswith("data: visual '"):
        return "visual '" + check.removeprefix("data: visual '").split("'", 1)[0] + "'"
    if problem.level == "model":
        name = object_name(check)
        return f"'{name}'" if name else ""
    return ""


def write_ledger(rows: list[dict], json_path: Path, csv_path: Path) -> None:
    json_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:  # the BOM: Excel reads it as UTF-8
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: "; ".join(map(str, v)) if isinstance(v, list) else v for k, v in row.items()})


def _how(key: str, resolving: RoundOutcome | None) -> str:
    if resolving is None:
        return ""
    status, text = resolving.said.get(key, ("", ""))
    if status == "FIXED":
        return text or f"fixed in round {resolving.round} ({resolving.summary or 'no summary'})"
    return (f"resolved in round {resolving.round}, which the agent didn't report as fixing it (fixed with "
            f"another target, or by a change for one): {resolving.summary or 'no summary'}")


def _why_open(problem: Problem, rounds: list[RoundOutcome]) -> str:
    if problem.status == "resolved":
        return ""
    reasons = []
    if problem.status == "parked":
        reasons.append(f"set aside: {problem.note}")
    if not problem.actionable:
        reasons.append("the agent can't change its cause")
    last = next((r.said[problem.key] for r in reversed(rounds) if problem.key in r.said), None)
    if last is not None and last[0] != "FIXED":
        reasons.append(f"the agent last said {last[0]}" + (f": {last[1]}" if last[1] else ""))
    elif last is not None:
        reasons.append("the agent reported it fixed, but the next assessment still found it")
    if not reasons:
        reasons.append("never targeted: the rounds ran out before it came up" if problem.attempts == 0
                       else "still open after the last round")
    return "; ".join(reasons)
