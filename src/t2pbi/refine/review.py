"""Measuring the migrated project: what each source of evidence finds wrong with it now.

Every assessment of a refinement round measures the files and Desktop through these functions, and
``refine.problems`` turns what they find into the issue list. Each returns its failures keyed the
way the issue list keys problems (``"<page>::<check>"``, ``"(model)::<check>"``) -> a detail:

- :func:`derived_failures` - the coverage checks derived from the workbook (fidelity.derived);
- :func:`validator_failures` - Microsoft's PBIR and TMDL validators, and the reference check of
  the report against its model;
- :func:`engine_failures` - what Desktop's model engine found: broken measures, a refresh that
  failed (measured when Desktop opens the project);
- :func:`untranslated_failures` - the calculations the first pass left untranslated that still
  are.

The agent can't influence any of them: they read the files and Desktop, not what it says.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from t2pbi.fidelity import read_project, score_structural
from t2pbi.fidelity.derived import derive_expectations
from t2pbi.fidelity.structural import CheckResult
from t2pbi.ir.tableau_ir import TableauWorkbook
from t2pbi.mapping.report import IssueSeverity
from t2pbi.refine.model_files import ModelFileError, ModelFiles
from t2pbi.refine.problems import (
    ENGINE_CHECK,
    MODEL,
    OPENS_CHECK,
    PROJECT,
    REFRESH_CHECK,
    REPORT,
    UNTRANSLATED_CHECK,
    VALIDATOR_CHECK,
)
from t2pbi.refine.report_files import title_text
from t2pbi.validate.pbir_cli import iter_diagnostics, run_pbir_validation
from t2pbi.validate.pbir_cli import iter_findings as pbir_findings
from t2pbi.validate.report_refs import check_report_references
from t2pbi.validate.tmdl_cli import definition_dir, run_tmdl_validation
from t2pbi.validate.tmdl_cli import iter_findings as tmdl_findings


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


# Whether Power BI Desktop opens the project: failing when it refused the files it was last given
# (open_desktop, sync_desktop).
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


# The model engine of a running Desktop finds model errors, "(model)::validator: engine: <what>",
# measured when Desktop opens the model (open_desktop, sync_desktop) since it needs it loaded.
REFRESH_FAILED = f"{MODEL}::{REFRESH_CHECK}"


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
