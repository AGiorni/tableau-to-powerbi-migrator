"""The handover brief: what a developer needs to pick up a migrated project and finish it.

Markdown, assembled from what the run already knows, with no model call of its own: what each
page is for (the visual judge's reading of the Tableau original, for pages with a screenshot),
the Tableau sheets on it and the Power BI visuals that stand for them; the data (each table's
source, columns, relationships); the model (measures and calculated columns as the final build has
them, which are still untranslated); what is still open and why the accelerator didn't fix it
(refine.ledger); what refinement changed round by round; and the first pass's known gaps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from t2pbi.fidelity.project import Project
from t2pbi.fidelity.structural import describe
from t2pbi.ir.powerbi_ir import PBIModel
from t2pbi.ir.tableau_ir import TableauWorkbook
from t2pbi.mapping.report import IssueSeverity, MigrationIssue
from t2pbi.refine.facts import tableau_facts
from t2pbi.refine.model_files import ModelFiles
from t2pbi.refine.problems import Problem, RoundOutcome

# Report stages of the first pass whose warnings are the known gaps (refinement's are its own).
_FIRST_PASS_STAGES = {"ingest", "parse", "model", "expression", "visual", "dashboard", "filter", "extract",
                      "tmdl", "pbir", "desktop", "assemble"}
_LITERAL = re.compile(r'^\s*(BLANK\(\)|TRUE\(\)|FALSE\(\)|-?\d+(\.\d+)?|"([^"]|"")*")\s*$', re.IGNORECASE)


@dataclass
class HandoverInputs:
    """What the brief is written from, as plain values (the node reads the state)."""

    workbook_file: str
    workbook: TableauWorkbook
    model: PBIModel | None
    project: Project
    project_dir: Path
    pbip_path: Path
    desktop_status: str | None
    problems: list[Problem] = field(default_factory=list)
    rounds: list[RoundOutcome] = field(default_factory=list)
    ledger: list[dict] = field(default_factory=list)
    intents: dict[str, str] = field(default_factory=dict)
    judge_scores: dict[str, int] = field(default_factory=dict)
    screenshots: set[str] = field(default_factory=set)
    final_round: int | None = None
    issues: list[MigrationIssue] = field(default_factory=list)
    # The run's pauses (its budget spent, the LLM lost, the user asked), each "why; decided: what".
    pauses: list[str] = field(default_factory=list)
    # More rounds given after it finished, each "after round k: N more round(s)…".
    extensions: list[str] = field(default_factory=list)


def render(h: HandoverInputs) -> str:
    when = datetime.now(UTC).astimezone()
    out = [f"# Handover: {Path(h.workbook_file).stem}", "",
           (f"Migrated from `{h.workbook_file}` by t2pbi, {when:%Y-%m-%d %H:%M}. "
            f"The project: `{h.pbip_path.name}`. This brief is written for the developer who finishes it."), ""]
    for section in (_summary, _pages, _data, _model, _open, _rounds, _gaps, _continue):
        out += section(h) + [""]
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- sections


def _summary(h: HandoverInputs) -> list[str]:
    pages = [p for p in h.project.pages if p.visibility != "HiddenInViewMode"]
    hidden = [p for p in h.project.pages if p.visibility == "HiddenInViewMode"]
    lines = ["## 1. Summary", "",
             f"- **Pages:** {len(pages)} ({', '.join(p.display_name for p in pages) or 'none'})"
             + (f", and {len(hidden)} hidden tooltip page(s)" if hidden else "")
             + f"; from {len(h.workbook.dashboards)} Tableau dashboard(s) and {len(h.workbook.worksheets)} worksheet(s).",
             "- **Power BI Desktop:** " + {
                 "open": "opens the project and loads its data.",
                 "refused": "**refuses to open the project** (see what's still open).",
                 "unavailable": "couldn't be used on this machine: the project isn't verified in Desktop.",
             }.get(h.desktop_status or "", "not run.")]
    if h.rounds:
        found = {p.key: p for p in h.problems}
        open_ = [p for p in h.problems if p.status != "resolved"]
        by_sev = ", ".join(f"S{n}: {sum(p.severity == n for p in open_)}" for n in range(5)
                           if any(p.severity == n for p in open_)) or "none"
        lines.append(f"- **Refinement:** {len(h.rounds) - 1} round(s); the project ends on round {h.final_round}. "
                     f"{len(found)} problem(s) found, {sum(p.status == 'resolved' for p in h.problems)} resolved, "
                     f"**{len(open_)} still open** ({by_sev}; "
                     f"{sum(p.status == 'parked' for p in h.problems)} of them set aside).")
    else:
        lines.append("- **Refinement:** not run: this is the first pass as the rules and the translator wrote it.")
    if h.pauses:
        lines.append(f"- **Paused {len(h.pauses)} time(s):**")
        lines.extend(f"  - {pause}." for pause in h.pauses)
    for extension in h.extensions:
        lines.append(f"- **Extended** {extension}.")
    lines.append("- Severity: S0 doesn't open or validate, S1 missing or empty, S2 means something else, "
                 "S3 behaves or slices differently, S4 looks different.")
    return lines


def _pages(h: HandoverInputs) -> list[str]:
    lines = ["## 2. Pages: what each is for", ""]
    for page in h.project.pages:
        kind = "tooltip page" if page.page_type == "Tooltip" else "page"
        lines.append(f"### {page.display_name} ({kind}, {len(page.visuals)} visual(s))")
        lines.append("")
        intent = h.intents.get(page.display_name)
        if intent:
            score = h.judge_scores.get(page.display_name)
            lines.append("**What it is for** (the visual judge's reading of the Tableau original"
                         + (f"; it rates the Power BI page {score}/10 against it" if score is not None else "")
                         + f"): {intent}")
        elif page.display_name in h.screenshots:
            lines.append("**What it is for:** not assessed (the judge couldn't look at it).")
        else:
            lines.append("**What it is for:** not assessed: no Tableau screenshot of it was given.")
        lines.append("")
        facts = tableau_facts(h.workbook, page.display_name)
        if "dashboard" in facts:
            shown = ", ".join(dict.fromkeys(s for s in facts.get("shows_sheets", []) if s)) or "none"
            lines.append(f"- Tableau: a dashboard showing {shown}"
                         + (f"; filter cards on {', '.join(facts['filter_cards'])}" if facts.get("filter_cards") else "")
                         + ".")
        elif "mark" in facts:
            lines.append(f"- Tableau: a worksheet, {facts['mark']} marks; columns {facts['columns_shelf'] or '-'}, "
                         f"rows {facts['rows_shelf'] or '-'}.")
        for visual in page.visuals:
            roles = "; ".join(f"{role}: {', '.join(describe(f) for f in fields)}" for role, fields in visual.roles.items())
            title = f" '{visual.title}'" if visual.title else ""
            source = f" (from sheet '{visual.sheet}')" if visual.sheet else ""
            lines.append(f"- Power BI: `{visual.visual_type}`{title}{source}" + (f": {roles}" if roles else ""))
        lines.append("")
    return lines


def _data(h: HandoverInputs) -> list[str]:
    lines = ["## 3. Data", ""]
    if h.model is None:
        return [*lines, "No model was built."]
    for table in h.model.tables:
        source = _source(table.partition.m_source if table.partition else "")
        lines.append(f"### {table.name}" + (" (hidden)" if table.is_hidden else ""))
        lines.append("")
        lines.append(f"- Source: {source}" + (f" (Tableau datasource `{table.source_datasource}`)" if table.source_datasource else ""))
        columns = [c for c in table.columns if c.expression is None]
        lines.append(f"- Columns ({len(columns)}): " + ", ".join(f"{c.name} ({c.data_type.value})" for c in columns))
        lines.append("")
    if h.model.relationships:
        lines.append("Relationships:")
        lines += [f"- {r.from_table}[{r.from_column}] → {r.to_table}[{r.to_column}] ({r.cardinality.value}, "
                  f"{r.cross_filter.value}{'' if r.is_active else ', inactive'})" for r in h.model.relationships]
    else:
        lines.append("No relationships.")
    return lines


def _model(h: HandoverInputs) -> list[str]:
    lines = ["## 4. Model: measures and calculated columns", "",
             ("As the final build has them. **Untranslated** ones still compute nothing (`BLANK()` or a "
              "constant): Tableau's formula is in the object's description."), ""]
    try:
        files = ModelFiles(h.project_dir)
    except Exception as exc:  # noqa: BLE001 - a brief without this section beats none
        return [*lines, f"(The model's files couldn't be read: {exc}.)"]
    count = 0
    for table in files.tables():
        for obj in files.objects(table):
            if obj["kind"] != "measure" and not obj["calculated"]:
                continue
            found = files.find(table, obj["name"])
            dax = (found.expression if found else "") or "BLANK()"
            untranslated = bool(_LITERAL.match(dax))
            count += 1
            lines.append(f"- **{obj['name']}** ({obj['kind']}{', calculated' if obj['kind'] == 'column' else ''}, "
                         f"table {table})" + (" — **untranslated**" if untranslated else "") + ":")
            lines.append("  ```dax")
            lines += [f"  {line}" for line in dax.splitlines()]
            lines.append("  ```")
    if not count:
        lines.append("No measures or calculated columns.")
    return lines


def _open(h: HandoverInputs) -> list[str]:
    lines = ["## 5. Still open, and why the accelerator didn't fix it", ""]
    rows = [r for r in h.ledger if r["status"] != "resolved"]
    if not h.rounds:
        return [*lines, ("Refinement didn't run, so nothing was measured against the Tableau original beyond "
                         "the first pass's own report (section 7).")]
    if not rows:
        return [*lines, "Nothing: every problem found was resolved."]
    lines += ["| Severity | Where | What | Attempts | Why it isn't fixed |", "|---|---|---|---|---|"]
    for r in rows:
        where = " / ".join(x for x in (r["page"], r["element"]) if x) or r["level"]
        lines.append(f"| {r['severity']} | {_cell(where)} | {_cell(r['key'].split('::', 1)[-1])}: "
                     f"{_cell(r['description'])} | {r['attempts']} | {_cell(r['why_not_resolved'])} |")
    return lines


def _rounds(h: HandoverInputs) -> list[str]:
    lines = ["## 6. What refinement changed", ""]
    if len(h.rounds) <= 1:
        return [*lines, "No refinement round ran."]
    for r in h.rounds[1:]:
        lines.append(f"- **Round {r.round}** (commit `{r.commit}`" + ("" if r.opened else ", Desktop refused it")
                     + f"): {(r.summary or 'no summary').rstrip('. ')}. Resolved {len(r.resolved)}, new {len(r.new)}, "
                     f"{len(r.still_open)} of its targets still open, {len(r.parked)} set aside"
                     + (f"; files changed: {', '.join(r.changed)}" if r.changed else "") + ".")
    return lines


def _gaps(h: HandoverInputs) -> list[str]:
    lines = ["## 7. The first pass's known gaps", ""]
    gaps = [i for i in h.issues if i.stage in _FIRST_PASS_STAGES
            and i.severity in (IssueSeverity.WARNING, IssueSeverity.ERROR)]
    if not gaps:
        return [*lines, "The first pass reported no warnings."]
    lines += [f"- {i.severity.value.upper()} ({i.stage}) {i.object_name}: {i.message}" for i in gaps]
    return lines


def _continue(h: HandoverInputs) -> list[str]:
    return [
        "## 8. How to continue", "",
        (f"- Open `{h.pbip_path.name}` in Power BI Desktop. A table whose source is a CSV snapshot reads it "
         "from the `data` folder next to the project, by its absolute path: to keep it working, leave the "
         "folder where it is, or point the table at the live source (Power Query)."),
        ("- The project folder is a git repository: the first commit is the first pass, then one commit per "
         "round (`git log`, `git show <commit>`)."),
        "- Every problem found, with its history: `problems.csv` / `problems.json`.",
        "- The visual judge's whole judgement of each page: `.refine/judge/round-<k>/`.",
    ]


# ---------------------------------------------------------------- helpers


def _source(m: str) -> str:
    if not m:
        return "no partition"
    csv = re.search(r'File\.Contents\("([^"]+\.csv)"\)', m, re.IGNORECASE)
    if csv:
        return f"a CSV snapshot of the workbook's packaged extract, `data/{Path(csv.group(1)).name}`"
    for pattern, name in ((r"Sql\.Database", "SQL Server"), (r"Excel\.Workbook", "an Excel workbook"),
                          (r"Csv\.Document", "a CSV file"), (r"PostgreSQL\.Database", "PostgreSQL"),
                          (r"Snowflake", "Snowflake"), (r"Odbc\.", "ODBC"), (r"Web\.Contents", "a web source")):
        if re.search(pattern, m):
            return f"{name} (live connection, as in Tableau)"
    first = next((line.strip() for line in m.splitlines() if "Source" in line), m.strip().splitlines()[0])
    return f"Power Query: `{first[:100]}`"


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
