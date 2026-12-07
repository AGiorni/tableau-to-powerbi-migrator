"""The review gate: decide whether the agent's change to a page is kept.

The agent only proposes; this decides, with checks the agent can't influence:

1. **Validators, derived checks and data facts (hard), compared before and after.** Validator
   errors (Microsoft's PBIR and TMDL checkers, the reference check of the report against its
   model, and — with Desktop running — the model engine: broken measures, a refresh that fails)
   and data facts (a visual with no data, with Desktop running) are failures keyed by page
   like the derived checks, so the same rule covers all three: nothing that
   passed before may fail now (a new validator error is refused), and at least one of the page's
   own failing checks or validator errors must now pass, unless the page had none (its problems
   came from the report or the judge only), in which case the judge must see an improvement. An
   error the first pass left is a problem to fix, not a veto on every change.
3. **Picture (soft).** With Desktop running, the judge's score for the page must not drop by
   more than ``JUDGE_TOLERANCE`` (the judge is an LLM: the same pair of images can score a point
   apart on two calls). A page whose picture never stops changing (a map still drawing) isn't
   judged at all, so its picture decides nothing (``t2pbi.desktop.capture``).

Kept changes become a git commit; refused ones are reverted (see ``refine.workspace``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from t2pbi.fidelity import read_project, score_structural
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.fidelity.structural import CheckResult
from t2pbi.ir.tableau_ir import TableauWorkbook
from t2pbi.mapping.report import IssueSeverity
from t2pbi.refine.model_files import ModelFileError, ModelFiles
from t2pbi.refine.problems import UNTRANSLATED_CHECK
from t2pbi.refine.report_files import title_text
from t2pbi.refine.worklist import OPENS_CHECK, PROJECT, ProblemSource, WorkItem
from t2pbi.validate.pbir_cli import iter_diagnostics, run_pbir_validation
from t2pbi.validate.pbir_cli import iter_findings as pbir_findings
from t2pbi.validate.report_refs import check_report_references
from t2pbi.validate.tmdl_cli import definition_dir, run_tmdl_validation
from t2pbi.validate.tmdl_cli import iter_findings as tmdl_findings

# Points the judge's score may drop before a change counts as making the picture worse.
JUDGE_TOLERANCE = 1


def failures(results: list[CheckResult]) -> dict[str, str]:
    """Failing checks keyed ``"<page>::<check>"`` (the key the gate compares) -> detail. A
    sheet seen on another sheet's page is keyed by that page, its check naming the visual."""

    return {f"{r.page_name}::{r.page_check}": r.detail for r in results if not r.passed}


def derived_failures(workbook: TableauWorkbook, workbook_file: str, project_dir: Path) -> dict[str, str]:
    """Every failing derived check for the project as it is on disk now."""

    return failures(score_structural(derive_expectations(workbook, workbook_file), read_project(project_dir)))


def report_errors(pbip_path: str | Path) -> list[str]:
    """Errors in the report files: Microsoft's PBIR validator and the reference check against the
    model (wrong fields, unknown or retiring visual types). What the agent's saves are checked with."""

    errors = [f"REFERENCE {p}" for p in check_report_references(Path(pbip_path).parent)]
    pbir = run_pbir_validation(pbip_path)
    if pbir is not None:
        errors += [f"PBIR {code}: {msg}" for sev, code, msg in pbir_findings(pbir) if sev is IssueSeverity.ERROR]
    return errors


# A validator failure's check starts with this, after the page: "<page>::validator: <what>".
VALIDATOR_CHECK = "validator: "
# Where an error that isn't on any page is keyed: the model (TMDL) or another report file.
MODEL, REPORT = "(model)", "(report)"
# Whether Power BI Desktop opens the project: failing when it refused the files Desktop was last
# given (open_desktop, sync_desktop). Like any check, a change that makes it fail is refused.
OPENS = f"{PROJECT}::{OPENS_CHECK}"


def validator_failures(pbip_path: str | Path) -> dict[str, str]:
    """Every validator error for the project on disk now, keyed like derived failures:
    ``"<page>::validator: <where>: <what>" -> detail``. A tool that isn't installed counts as clean."""

    project_dir = Path(pbip_path).parent
    pages = _page_names(project_dir)
    found: dict[str, str] = {}
    for problem in check_report_references(project_dir):
        page = pages.get(_page_folder(problem.file), REPORT)
        where = problem.where.split(", ", 1)[1] if ", " in problem.where else "page"
        found[f"{page}::{VALIDATOR_CHECK}{where}: {problem.message}"] = problem.message
    pbir = run_pbir_validation(pbip_path)
    for diag in iter_diagnostics(pbir) if pbir is not None else []:
        if diag["severity"] is not IssueSeverity.ERROR:
            continue
        file = Path(diag["file"]) if diag["file"] else None
        message = diag["message"]
        if file is not None and message.endswith(f": {diag['file']}"):
            message = message[: -len(diag["file"]) - 2]  # the absolute path, already in the key
        page = pages.get(_page_folder(file), REPORT) if file else REPORT
        found[f"{page}::{VALIDATOR_CHECK}{_location(file)}: {diag['code']} {message}"] = message
    tmdl = run_tmdl_validation(definition_dir(pbip_path))
    for severity, where, message in tmdl_findings(tmdl) if tmdl is not None else []:
        if severity is IssueSeverity.ERROR:
            found[f"{MODEL}::{VALIDATOR_CHECK}{where}: {message}"] = message
    return found


# The model engine of a running Desktop is a validator too: its findings are model errors
# "(model)::validator: engine: <what>", measured when Desktop opens the model (open_desktop,
# sync_desktop) rather than on every check, since it needs the model loaded.
ENGINE_CHECK = f"{VALIDATOR_CHECK}engine: "
REFRESH_FAILED = f"{MODEL}::{ENGINE_CHECK}data refresh"


def engine_failures(broken: dict[str, str], refresh_error: str | None = None) -> dict[str, str]:
    """The engine's findings keyed like the other failures: broken measures (name -> error) and a
    refresh that failed."""

    found = {f"{MODEL}::{ENGINE_CHECK}measure '{name}'": error for name, error in broken.items()}
    if refresh_error is not None:
        found[REFRESH_FAILED] = f"the data didn't load: {refresh_error}"
    return found


# DAX that computes nothing: BLANK(), a number, a string, TRUE() or FALSE(). The first pass already
# writes a constant Tableau formula as its number, so an untranslated calculation can't legitimately
# become one.
_LITERAL_DAX = re.compile(r'^\s*(?:BLANK\(\)|TRUE\(\)|FALSE\(\)|-?\d+(?:\.\d+)?|"(?:[^"]|"")*")\s*$', re.IGNORECASE)
_TODO = "TODO: translate from Tableau calc:"


def untranslated_failures(untranslated: dict[str, str], project_dir: str | Path) -> dict[str, str]:
    """The calculations the first pass left untranslated that still are, keyed
    ``"(model)::untranslated: measure 'X'"`` or ``"(model)::untranslated: column 'T'[X]"`` -> what
    it is now and what Tableau computes. One is fixed once it has DAX of its own: not BLANK(), not
    a bare literal. One deleted since still fails: deleting a calculation doesn't translate it."""

    if not untranslated:
        return {}
    try:
        model = ModelFiles(project_dir)
    except (ModelFileError, OSError):
        return {}
    found: dict[str, str] = {}
    for key, kind in untranslated.items():
        table, _, name = key.partition("::")
        label = f"measure '{name}'" if kind == "measure" else f"column '{table}'[{name}]"
        obj = model.find(table, name)
        if obj is None:
            found[f"{MODEL}::{UNTRANSLATED_CHECK}{label}"] = "deleted, not translated"
            continue
        if _LITERAL_DAX.match(obj.expression or "BLANK()"):
            lines = [line.strip().removeprefix("///").strip() for line in obj.text.splitlines() if line.strip().startswith("///")]
            said = " ".join(lines)
            formula = said.split(_TODO, 1)[1].strip() if _TODO in said else ""
            found[f"{MODEL}::{UNTRANSLATED_CHECK}{label}"] = (
                f"still {obj.expression or 'BLANK()'}" + (f"; Tableau computes: {formula}" if formula else "")
            )
    return found


def is_engine_key(key: str) -> bool:
    return key.split("::", 1)[-1].startswith(ENGINE_CHECK)


def _page_names(project_dir: Path) -> dict[str, str]:
    """Page folder name -> page display name."""

    names = {}
    for page_json in project_dir.glob("*.Report/definition/pages/*/page.json"):
        try:
            names[page_json.parent.name] = json.loads(page_json.read_text(encoding="utf-8")).get("displayName", "")
        except (OSError, ValueError):
            continue
    return names


def _page_folder(file: Path | None) -> str | None:
    """The page folder a report file is in (``pages/<folder>/...``), or None."""

    parts = file.parts if file is not None else ()
    return parts[parts.index("pages") + 1] if "pages" in parts and parts.index("pages") + 1 < len(parts) - 1 else None


def _location(file: Path | None) -> str:
    if file is None or file.name != "visual.json":
        return "page" if file is not None and file.name == "page.json" else "report"
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"visual '{file.parent.name}'"
    return f"visual '{title_text(raw.get('visual') or {}) or raw.get('name') or file.parent.name}'"


@dataclass
class ReviewVerdict:
    accepted: bool
    reasons: list[str] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)


def judge_verdict(
    item: WorkItem,
    before: dict[str, str],
    after: dict[str, str],
    score_before: int | None = None,
    score_after: int | None = None,
) -> ReviewVerdict:
    """Apply the gates to one page's change (pure: every input is already measured).
    ``before`` and ``after`` hold every failing derived check and validator error."""

    reasons: list[str] = []
    broke = sorted(set(after) - set(before))
    new_errors = [k for k in broke if _is_validator(k)]
    if new_errors:
        reasons.append("validators reject it: " + "; ".join(k.split("::", 1)[1] for k in new_errors[:3]))
    newly_failing = [k for k in broke if not _is_validator(k)]
    if newly_failing:
        reasons.append("now failing: " + "; ".join(f"{k} ({after[k]})" for k in newly_failing[:5]))

    targets = {
        f"{item.page}::{p.check}" for p in item.problems
        if p.source in (ProblemSource.DERIVED, ProblemSource.VALIDATOR, ProblemSource.DATA, ProblemSource.DESKTOP)
    }
    fixed = sorted(t for t in targets if t in before and t not in after)
    judged = score_before is not None and score_after is not None
    if targets and not fixed:
        reasons.append("none of the page's failing checks passes now")
    if not targets and not (judged and score_after > score_before):
        reasons.append("no measurable improvement (the judge's score didn't rise)")
    if judged and score_after < score_before - JUDGE_TOLERANCE:
        reasons.append(f"the picture got worse (judge {score_before}/10 -> {score_after}/10)")

    if reasons:
        return ReviewVerdict(accepted=False, reasons=reasons, fixed=fixed)
    accepted = [f"fixed: {', '.join(k.split('::', 1)[1] for k in fixed)}"] if fixed else []
    if judged:
        accepted.append(f"judge {score_before}/10 -> {score_after}/10")
    return ReviewVerdict(accepted=True, reasons=accepted, fixed=fixed)


def _is_validator(key: str) -> bool:
    return key.split("::", 1)[-1].startswith(VALIDATOR_CHECK)
