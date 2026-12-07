"""The refinement agent: one page, one short conversation, the report's own files.

For each work item the agent gets a fresh conversation: a fixed system prompt, then a brief with
the Tableau facts for the page (from the Tableau IR), what the Power BI page shows now, the
problems to fix, any reasons an earlier attempt was refused, and — when Desktop is running — the
Tableau reference image and the current Power BI screenshot.

It edits the report's PBIR JSON directly, as Microsoft's report-authoring skill does: it reads a
file, looks up visual roles, formatting properties and literal encodings with Microsoft's
``powerbi-report-author`` CLI, and saves the file whole (:mod:`t2pbi.refine.report_files` keeps
writes inside the report's page files). It changes the model one measure or calculated column at a
time, in TMDL (:mod:`t2pbi.refine.model_files`). Every save is validated (a model save also by the
model engine when Desktop is open) and the errors go back to it, so it repairs its own mistakes;
it proposes, and the review step decides.
"""

from __future__ import annotations

import functools
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from t2pbi.desktop.refusal import DesktopRefusal
from t2pbi.fidelity.derived import field_spec
from t2pbi.fidelity.visual import image_block
from t2pbi.ir.tableau_ir import TableauWorkbook, strip_brackets
from t2pbi.llm import message_text, provider_error_message
from t2pbi.refine.model_files import ModelFileError, ModelFiles
from t2pbi.refine.report_files import ReportFileError, ReportFiles
from t2pbi.refine.worklist import WorkItem
from t2pbi.validate.pbir_cli import run_report_author

SYSTEM_PROMPT = """\
You repair one page of a Power BI report that was migrated automatically from Tableau, so that it
shows what the Tableau original shows (or the project itself, when Power BI Desktop won't open
it). The report is in PBIR format: one page.json per page and one visual.json per visual. You
read those files, change them, and save them whole. The semantic model is in TMDL: you can add,
change or delete its measures and calculated columns, one at a time.

How to work:
- Read before you write: read_visual (or read_page) gives you the file as it is now.
- Look things up instead of guessing: lookup_visual_type for a visual type's data roles (which
  take columns, "Grouping", or measures, "Measure"), lookup_formatting for formatting objects and
  properties, encode_literal for literal values, list_model_fields for the tables, columns and
  measures a field may reference.
- Make the smallest change that fixes the listed problems. Keep "$schema", "name",
  "position" and "annotations" (they tie the visual to its Tableau sheet) as they are unless the
  fix needs otherwise; don't restyle anything else.
- Every save is validated. Fix each error it reports, then call check_page to see which of the
  page's problems remain; continue until they're fixed or can't be fixed with these files.
- A refused call says why; adjust instead of repeating it.
- When a problem needs the model (a column Tableau computes per row, a date level, a measure the
  first pass got wrong or left untranslated), change the model first, then bind the report to it.
  A model save is checked by Power BI's engine when Desktop is open: fix the DAX errors it reports.
  Other pages may use a measure you change or delete; nothing that worked before may break.

PBIR shapes, copied from files this migrator writes (follow the files you read):
- A field in a role: {"field": <field>, "queryRef": "...", "nativeQueryRef": "..."} in
  visual.query.queryState.<Role>.projections. A column: {"Column": {"Expression": {"SourceRef":
  {"Entity": "Orders"}}, "Property": "Region"}}, queryRef "Orders.Region", nativeQueryRef
  "Region". A measure: the same with "Measure" instead of "Column". A sum of a column:
  {"Aggregation": {"Expression": {"Column": ...}, "Function": 0}}, queryRef "Sum(Orders.Sales)",
  nativeQueryRef "Sum of Sales" (Function: 0 Sum, 1 Average, 2 Distinct count, 3 Min, 4 Max,
  5 Count, 6 Median).
- Sort: visual.query.sortDefinition = {"sort": [{"field": <field>, "direction": "Ascending"}],
  "isDefaultSort": false}.
- Title: visual.visualContainerObjects.title = [{"properties": {"show": <true literal>,
  "text": <string literal>}}]; literals come from encode_literal.

TMDL shapes (write_model_object takes ONE object: its header unindented, its properties indented
one tab; names with spaces or punctuation in single quotes, ' doubled):
- measure 'Profit Ratio' = DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))
  	formatString: 0.0%
- column 'Order Month' = DATE(YEAR('Orders'[Order Date]), MONTH('Orders'[Order Date]), 1)
  	dataType: dateTime
  	summarizeBy: none
  (a calculated column; dataType is one of string, int64, double, decimal, dateTime, boolean)
- A multi-line expression goes after "=" on lines indented TWO tabs more than the header (one more
  than its properties); otherwise the next property is read as part of the DAX.
- A field bound in the report must be of the right kind: a calculated column is a "Column" there
  (in a Grouping role, e.g. Category or Series), a measure a "Measure".

Tableau -> Power BI correspondences that often matter (the facts use specs: "Sales:sum" is a sum
of Sales, "profit ratio:measure" a model measure, "Order Date:month" a date by month):
- A Tableau calculation used as a dimension (on Colour, Rows, Columns, Detail; its facts spec
  isn't an aggregation) is a calculated column, not a measure: row by row, with
  CALCULATE(..., ALLEXCEPT('Table', 'Table'[Key])) where Tableau fixes a level of detail. If the
  first pass made it a measure, replace it with a column of the same name and rebind the visuals.
- A date at a level on a shelf ("Order Date:month") is shown at that level: a calculated column
  that truncates the date (DATE(YEAR(d), MONTH(d), 1) for months, DATE(YEAR(d), 1, 1) for years),
  bound instead of the date. Keep it a date (dateTime), so it sorts and plots in time order.
- Anything aggregated (sums, ratios, counts) stays a measure; don't make a column of it.
- Tableau stacks area marks by default: stackedAreaChart, not areaChart.
- A dimension on Tableau's Colour shelf splits the series: the "Series" role (Legend).
- Fields on Tableau's Tooltip shelf go in the "Tooltips" role.
- A sheet embedded in another sheet's tooltip ("viz in tooltip") is a report-page tooltip: its
  page.json gets "type": "Tooltip", "visibility": "HiddenInViewMode", "displayOption":
  "ActualSize", width 320, height 240 (scale its visuals' positions to fit) and "pageBinding":
  {"name": <a new id>, "type": "Tooltip"}; the hovered visual on the host page gets
  visualContainerObjects.visualTooltip = [{"properties": {"show": <true literal>,
  "type": <'Canvas' literal>, "section": <literal of the tooltip page's "name">}}].
- The title Tableau displays is the visual's title; filter values Tableau inserts into it can be left out.
- Maps stay azureMap (Microsoft is retiring map and filledMap, and the validator refuses them).
- A sheet hidden in Tableau has no page of its own: it's a visual on its dashboard's page.
  Problems named "visual '<sheet>': ..." are about that visual.

When the work is the project itself ("(project)"): Power BI Desktop refuses to open it, so no page
can be checked until it does. You get what Desktop said (its message, and an image of its dialog)
and the TMDL of the objects it names. Make it open with the smallest change to those objects;
call open_in_desktop to see whether it opens now (about 40 seconds, a few tries per run). What
makes Desktop refuse a project that passes the validators:
- A circular dependency. A calculated column whose DAX transitions context (CALCULATE, a measure
  reference) or scans its own table (FILTER(ALL('T')), SUMMARIZE('T', ...)) depends on every
  column of its table, the calculated ones included; two such columns in one table are a cycle.
  Remove the row's other filters (CALCULATE(..., ALLEXCEPT('T', 'T'[Key]...)) or ALL('T')), compute
  it from the row's own columns, or make it a measure if it is an aggregate.
- A sort-by column computed from the column it sorts (sortByColumn plus the expression is a cycle).
- A measure name used twice in the model, or a measure named like a column of its table.
Keep what the calculation means; don't delete an object unless nothing else works, and say so.

Finish with ONE line, which becomes the commit message:
"CHANGED: <what you changed>" or "NO CHANGE: <why nothing could be done>".
"""


@dataclass
class AgentRun:
    summary: str
    tool_calls: int = 0
    error: str | None = None


def tableau_facts(workbook: TableauWorkbook, sheet: str) -> dict[str, Any]:
    """What the Tableau sheet shows, as field specs ("Sales:sum", "Order Date:month")."""

    calcs = {strip_brackets(c.name): c for ds in workbook.datasources for c in ds.calculated_fields}
    names = workbook.display_names()
    spec = lambda ref: str(field_spec(ref, calcs, names))
    for ws in workbook.worksheets:
        if ws.name != sheet:
            continue
        return {
            "sheet": ws.name,
            "mark": ws.mark_class,
            "columns_shelf": [spec(r) for r in ws.cols],
            "rows_shelf": [spec(r) for r in ws.rows],
            "encodings": {e.kind: spec(e.field) for e in ws.encodings},
            "measure_values": [spec(r) for r in ws.measure_names],
            "map": ws.is_map,
            "title": ws.title or ws.name,
            "title_inserts_filter_values_of": ws.title_fields,
            "sort": [
                {"field": spec(s.by or s.dimension), "sorts": spec(s.dimension), "direction": s.direction}
                for s in ws.sorts
            ],
            "shown_in_tooltip_of": [w.name for w in workbook.worksheets if ws.name in w.tooltip_sheets],
            "embeds_in_its_tooltip": ws.tooltip_sheets,
        }
    for dash in workbook.dashboards:
        if dash.name == sheet:
            shown = [z.worksheet for z in dash.zones if z.kind == "worksheet"]
            hidden = [ws.name for ws in workbook.worksheets if ws.hidden and ws.name in shown]
            facts: dict[str, Any] = {
                "dashboard": dash.name,
                "shows_sheets": shown,
                "filter_cards": [spec(z.field) for z in dash.zones if z.kind == "filter" and z.field],
            }
            if hidden:
                # Hidden in Tableau: they have no page of their own, so this page is the only
                # place their visuals are fixed.
                facts["hidden_sheets_shown_here"] = {name: tableau_facts(workbook, name) for name in hidden}
            return facts
    return {"sheet": sheet, "note": "not found in the Tableau workbook"}


def build_brief(
    item: WorkItem,
    facts: dict[str, Any],
    current: dict[str, Any],
    images: list[tuple[str, Path]],
) -> list[dict[str, Any]]:
    """The first user message: text, then labelled images."""

    lines = [
        f'Fix the Power BI page "{item.page}".',
        "",
        "Tableau original (facts from the workbook):",
        json.dumps(facts, indent=1, ensure_ascii=False),
        "",
        "Power BI page now:",
        json.dumps(current, indent=1, ensure_ascii=False),
        "",
        "Problems found:",
        *[f"- [{p.source.value}] {p.check}: {p.detail}" for p in item.problems],
    ]
    if item.feedback:
        lines += ["", "An earlier attempt on this page was refused by the review:", *[f"- {f}" for f in item.feedback]]
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    for label, path in images:
        content += [{"type": "text", "text": label}, image_block(path)]
    return content


def build_project_brief(item: WorkItem, refusal: DesktopRefusal | None, model: ModelFiles) -> list[dict[str, Any]]:
    """The first user message when Desktop refuses the project: what it said, the TMDL of the
    objects it names, the model's calculated objects, and the image of its dialog."""

    named: dict[str, str] = {}
    for ref in refusal.objects if refusal else []:
        table, _, name = ref.partition("[")
        try:
            named[ref] = model.read_object(table.strip("'").replace("''", "'"), name.rstrip("]"))
        except ModelFileError as exc:
            named[ref] = f"(not readable: {exc})"
    calculated = {
        table: [f"{o['kind']} {o['name']}" for o in model.objects(table) if o["kind"] == "measure" or o["calculated"]]
        for table in model.tables()
    }
    lines = [
        "Power BI Desktop refuses to open this project. Make it open.",
        "",
        "What Desktop said:",
        refusal.summary if refusal else "(nothing readable)",
    ]
    if named:
        lines += ["", "The objects it names, as they are now:"]
        for ref, tmdl in named.items():
            lines += [f"{ref}:", tmdl, ""]
    lines += ["The model's measures and calculated columns, per table:", json.dumps(calculated, indent=1, ensure_ascii=False)]
    if item.feedback:
        lines += ["", "An earlier attempt was refused by the review:", *[f"- {f}" for f in item.feedback]]
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    if refusal and refusal.image and Path(refusal.image).is_file():
        content += [{"type": "text", "text": "Image: Desktop's dialog."}, image_block(Path(refusal.image))]
    return content


# Lookup answers longer than this are cut (a formatting search can run to several KB).
_LOOKUP_LIMIT = 6000


def make_tools(
    files: ReportFiles,
    page: str,
    validate: Callable[[], list[str]],
    run_checks: Callable[[], str],
    model: ModelFiles | None = None,
    validate_model: Callable[[], tuple[list[str], str | None]] | None = None,
    try_in_desktop: Callable[[], str] | None = None,
) -> list:
    """The agent's tools. Reads and writes default to its own page but may name another (a
    viz-in-tooltip link is set on the host page's visual). Every report save is followed by
    ``validate`` and every model save by ``validate_model`` (its errors, and a note when the
    model engine couldn't check the DAX); the errors are returned with the save. Refusals come
    back as text. Without ``model``, the agent has no model tools; with ``try_in_desktop`` (while
    Desktop refuses the project) it can open the project to see whether a change made it open.

    One lock serializes the tools: when the model asks for several tool calls in one message, the
    agent's tool node runs them on parallel threads, and two saves of one file would otherwise
    interleave.
    """

    from langchain_core.tools import StructuredTool

    lock = threading.Lock()

    def guarded(fn: Callable[..., Any]) -> Callable[..., str]:
        @functools.wraps(fn)  # keeps the signature: the tool's argument schema comes from it
        def run(*args: Any, **kwargs: Any) -> str:
            with lock:
                try:
                    return str(fn(*args, **kwargs))
                except (ReportFileError, ModelFileError) as exc:
                    return f"Refused: {exc}"
        return run

    def saved(message: str, errors: list[str] | None = None, note: str | None = None) -> str:
        errors = validate() if errors is None else errors
        message = message[:1].upper() + message[1:]
        note = f" {note}" if note else ""
        if not errors:
            return f"{message}. Validation: no errors.{note}"
        listed = "\n".join(f"- {e}" for e in errors[:15])
        more = f"\n(and {len(errors) - 15} more)" if len(errors) > 15 else ""
        return f"{message}, but the project now has {len(errors)} error(s); fix them:\n{listed}{more}{note}"

    def saved_model(message: str) -> str:
        assert validate_model is not None
        errors, note = validate_model()
        return saved(message, errors, note)

    def lookup(*cli_args: str) -> str:
        result = run_report_author(*cli_args)
        if result is None:
            return "Lookup unavailable: Microsoft's powerbi-report-author CLI isn't installed."
        text = json.dumps(result, ensure_ascii=False)
        return text if len(text) <= _LOOKUP_LIMIT else text[:_LOOKUP_LIMIT] + " …(cut; narrow the lookup)"

    def list_pages() -> str:
        """Every report page with its visuals: name (for the file tools), type and title."""
        return json.dumps(files.pages(), ensure_ascii=False)

    def read_page(page_name: str | None = None) -> str:
        """The page.json of your page (or of `page_name`, a page's display name)."""
        return files.read_page(page_name or page)

    def read_visual(visual: str, page_name: str | None = None) -> str:
        """A visual's visual.json; `visual` is its name, its title, or the Tableau sheet it shows.
        On your page unless `page_name` names another."""
        return files.read_visual(page_name or page, visual)

    def write_page(content: str, page_name: str | None = None) -> str:
        """Save a page's page.json: the whole file, as one JSON object (keep its "name").
        Validated after saving."""
        return saved(files.write_page(page_name or page, content))

    def write_visual(visual: str, content: str, page_name: str | None = None) -> str:
        """Save a visual's visual.json: the whole file, as one JSON object (keep its "name"). A
        new `visual` name creates a visual, with that name in its JSON. Validated after saving."""
        return saved(files.write_visual(page_name or page, visual, content))

    def list_model_fields() -> str:
        """Every table's columns and measures in the semantic model: the only names a field may use."""
        return json.dumps(files.model_fields(), ensure_ascii=False)

    def lookup_visual_type(visual_type: str) -> str:
        """A visual type's data roles (Grouping = columns, Measure = measures), required roles,
        limits and formatting objects. visual_type "list" lists every type."""
        if visual_type == "list":
            return lookup("catalog", "list")
        return lookup("catalog", "describe", visual_type)

    def lookup_formatting(visual_type: str, object_name: str | None = None, search: str | None = None) -> str:
        """Formatting for a visual type: its formatting objects; with `object_name`, that
        object's properties; with `search`, properties matching a regex (e.g. "label|color")."""
        if search:
            return lookup("formatting", "search", visual_type, search)
        if object_name:
            return lookup("formatting", "describe-object", visual_type, object_name)
        return lookup("formatting", "list-objects", visual_type)

    def encode_literal(value: str, kind: str) -> str:
        """A value as a PBIR literal expression; kind is bool, number, integer, string, color or
        themeColor (e.g. "Profit Ratio by City", "string")."""
        return lookup("expr", "encode", value, "--kind", kind)

    def check_page() -> str:
        """Re-run the checks for your page and the validators; list what's still wrong."""
        return run_checks()

    def list_model_objects(table: str) -> str:
        """A table's measures and columns: kind, name, and whether it's calculated (only measures
        and calculated columns can be changed)."""
        assert model is not None
        return json.dumps(model.objects(table), ensure_ascii=False)

    def read_model_object(table: str, name: str) -> str:
        """One measure's or column's TMDL, as write_model_object takes it."""
        assert model is not None
        return model.read_object(table, name)

    def write_model_object(table: str, tmdl: str) -> str:
        """Add a measure or calculated column to `table`, or replace the measure or calculated
        column of the same name (a measure may become a column and back): ONE object in TMDL.
        Validated after saving, its DAX by the model engine when Desktop is open."""
        assert model is not None
        return saved_model(model.write_object(table, tmdl))

    def delete_model_object(table: str, name: str) -> str:
        """Delete a measure or calculated column (report fields that use it become errors to fix)."""
        assert model is not None
        return saved_model(model.delete_object(table, name))

    def open_in_desktop() -> str:
        """Open the project as it is now in Power BI Desktop (about 40 seconds; a few tries per
        run): whether it opens, or what Desktop says when it still refuses it."""
        assert try_in_desktop is not None
        return try_in_desktop()

    tools = [list_pages, read_page, read_visual, write_page, write_visual, list_model_fields,
             lookup_visual_type, lookup_formatting, encode_literal, check_page]
    if model is not None and validate_model is not None:
        tools += [list_model_objects, read_model_object, write_model_object, delete_model_object]
    if try_in_desktop is not None:
        tools.append(open_in_desktop)
    return [StructuredTool.from_function(guarded(fn), name=fn.__name__, description=fn.__doc__) for fn in tools]


def run_agent(chat_model: Any, tools: list, brief: list[dict[str, Any]], max_steps: int = 25) -> AgentRun:
    """Run one agent conversation of at most ``max_steps`` model calls. Never raises: a failed or
    cut-off run is reported, and whatever it changed still goes through the review."""

    from langchain.agents import create_agent
    from langchain.agents.middleware import ModelCallLimitMiddleware
    from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
    from langchain_core.messages import AIMessage, HumanMessage

    agent = create_agent(
        chat_model,
        tools,
        system_prompt=SYSTEM_PROMPT,
        middleware=[ModelCallLimitMiddleware(run_limit=max_steps, exit_behavior="error")],
    )
    try:
        # A model call, its middleware hooks and its tool calls are several graph steps: the budget,
        # not LangGraph's recursion limit, must be what stops a long run.
        result = agent.invoke({"messages": [HumanMessage(content=brief)]}, {"recursion_limit": 6 * max_steps + 10})
    except ModelCallLimitExceededError:
        return AgentRun(summary="", error=f"stopped after {max_steps} model calls (budget)")
    except Exception as exc:  # noqa: BLE001 - provider errors and the like end this item, not the run
        return AgentRun(summary="", error=provider_error_message(exc))
    messages = result.get("messages", [])
    calls = sum(len(getattr(m, "tool_calls", []) or []) for m in messages if isinstance(m, AIMessage))
    final = next((m for m in reversed(messages) if isinstance(m, AIMessage) and not m.tool_calls), None)
    text = message_text(final) if final is not None else ""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    for prefix in ("CHANGED:", "NO CHANGE:"):
        if line.upper().startswith(prefix):
            line = line[len(prefix):].strip()
    return AgentRun(summary=line[:300], tool_calls=calls)
