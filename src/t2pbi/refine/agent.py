"""The refinement agent: one conversation per round, several problems at once, the project's own files.

Each round the agent gets a fresh conversation: a fixed system prompt, then a brief with the
round's problems (the most severe on the list, ranked by code), the rest of the list as context,
and the evidence for the targets: the Tableau facts and screenshots and what each page shows now,
the TMDL of each model object with what Tableau computes and the translator's own rules, and what
Desktop said if it refuses the project. It plans which problems share a cause, fixes them, and
reports on each (:func:`round_report`); the assessment after the round decides what is resolved.

It edits the report's PBIR JSON directly, as Microsoft's report-authoring skill does: it reads a
file, looks up visual roles, formatting properties and literal encodings with Microsoft's
``powerbi-report-author`` CLI, and saves the file whole (:mod:`t2pbi.refine.report_files` keeps
writes inside the report's page files). It changes the model one measure or calculated column at a
time, in TMDL (:mod:`t2pbi.refine.model_files`). Every save is validated (a model save also by the
model engine when Desktop is open) and the errors go back to it, so it repairs its own mistakes;
it proposes, and the next assessment measures what it achieved.
"""

from __future__ import annotations

import functools
import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from t2pbi.desktop.refusal import DesktopRefusal
from t2pbi.fidelity.derived import field_spec
from t2pbi.fidelity.visual import image_block
from t2pbi.ir.tableau_ir import TableauWorkbook, strip_brackets
from t2pbi.llm import message_text, provider_error_message
from t2pbi.observe.usage import Usage, counting_usage
from t2pbi.refine.model_files import ModelFileError, ModelFiles
from t2pbi.refine.problems import Problem
from t2pbi.refine.report_files import ReportFileError, ReportFiles
from t2pbi.validate.pbir_cli import run_report_author

SYSTEM_PROMPT = """\
You fix a round of problems in a Power BI project migrated automatically from Tableau, so that it
shows what the Tableau original shows. The problems are numbered, most severe first; several may
share a cause (a measure shown on many pages, one setting behind two mismatches), so plan first:
which to fix together, and in what order. You may also fix a problem further down the list that has
the same cause. The report is in PBIR format: one page.json per page and one visual.json per
visual; you read those files, change them, and save them whole (as a JSON object, not as a string),
naming the page each time. The
semantic model is in TMDL: you can add, change or delete its measures and calculated columns, one
at a time. After the round everything is measured again: Desktop, the validators, the model engine
and the visual judge, so say what you did, not what you hope.

How to work:
- Read before you write: read_visual (or read_page) gives you the file as it is now.
- Look things up instead of guessing: lookup_visual_type for a visual type's data roles (which
  take columns, "Grouping", or measures, "Measure"), lookup_formatting for formatting objects and
  properties, encode_literal for literal values, list_model_fields for the tables, columns and
  measures a field may reference.
- Make the smallest change that fixes the listed problems. Keep "$schema", "name",
  "position" and "annotations" (they tie the visual to its Tableau sheet) as they are unless the
  fix needs otherwise; don't restyle anything else.
- Every save is validated. Fix each error it reports, then call check_issues to see which of the
  round's problems remain and whether anything now fails that didn't; continue until they're fixed
  or can't be fixed with these files.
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

A model problem (a measure or calculated column left untranslated, as BLANK(), or that Power BI's
engine finds broken): give it correct DAX for what the Tableau calculation computes. You get its
TMDL, what Tableau computes, and the rules the first-pass translator followed. Keep its name and
kind (measure or column), so the visuals that show it keep working; reference only the model's
fields (list_model_fields). A constant isn't a translation.

When the project itself is a problem ("(project)::opens in Desktop"), Power BI Desktop refuses to
open it, so no page can be checked until it does: fix it first. You get what Desktop said (its
message, and an image of its dialog) and the TMDL of the objects it names. Make it open with the
smallest change to those objects; call open_in_desktop to see whether it opens now (about 40
seconds, a few tries per round). What makes Desktop refuse a project that passes the validators:
- A circular dependency. A calculated column whose DAX transitions context (CALCULATE, a measure
  reference) or scans its own table (FILTER(ALL('T')), SUMMARIZE('T', ...)) depends on every
  column of its table, the calculated ones included; two such columns in one table are a cycle.
  Remove the row's other filters (CALCULATE(..., ALLEXCEPT('T', 'T'[Key]...)) or ALL('T')), compute
  it from the row's own columns, or make it a measure if it is an aggregate.
- A sort-by column computed from the column it sorts (sortByColumn plus the expression is a cycle).
- A measure name used twice in the model, or a measure named like a column of its table.
Keep what the calculation means; don't delete an object unless nothing else works, and say so.

Finish with a report: first ONE line, the round's commit message ("CHANGED: <what you changed>" or
"NO CHANGE: <why nothing could be done>"), then one line per problem of the round, by its number:
"FIXED 2", "TRIED 3: <what you tried>", or "SKIPPED 4: <why it can't be fixed here>". A problem you
skip with a reason isn't given to you again.
"""


@dataclass
class AgentRun:
    summary: str
    tool_calls: int = 0
    error: str | None = None
    text: str = ""  # the final message whole: the round report
    model_calls: int = 0  # answered, including those of a run that ended early
    usage: Usage = field(default_factory=Usage)


_REPORT_LINE = re.compile(r"^\s*(FIXED|TRIED|SKIPPED)\s+\[?(\d+)\]?\s*[:.-]?\s*(.*)$", re.IGNORECASE)


def round_report(text: str, targets: list[str]) -> dict[str, tuple[str, str]]:
    """The agent's account of each target, from its final message: key -> (FIXED | TRIED |
    SKIPPED, what it said). Targets it didn't mention aren't in it."""

    found: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        match = _REPORT_LINE.match(line)
        if match and 1 <= int(match.group(2)) <= len(targets):
            found[targets[int(match.group(2)) - 1]] = (match.group(1).upper(), match.group(3).strip())
    return found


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


def project_evidence(refusal: DesktopRefusal | None, model: ModelFiles) -> tuple[str, Path | None]:
    """What Desktop said when it refused the project, the TMDL of the objects it names and the
    model's calculations; and the image of its dialog."""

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
    lines = ["Power BI Desktop refuses to open the project. What it said:", refusal.summary if refusal else "(nothing readable)"]
    if named:
        lines += ["", "The objects it names, as they are now:"]
        for ref, tmdl in named.items():
            lines += [f"{ref}:", tmdl, ""]
    lines += ["The model's measures and calculated columns, per table:", json.dumps(calculated, indent=1, ensure_ascii=False)]
    image = Path(refusal.image) if refusal and refusal.image and Path(refusal.image).is_file() else None
    return "\n".join(lines), image


def build_round_brief(
    round_no: int,
    targets: list[Problem],
    others: list[Problem],
    parked: list[Problem],
    evidence: list[tuple[str, str]],
    images: list[tuple[str, Path]],
) -> list[dict[str, Any]]:
    """The first user message of a round: the numbered targets, the rest of the list, then the
    evidence (titled sections) and the labelled images."""

    def line(p: Problem) -> str:
        where = f" (pages: {', '.join(p.pages[:4])}{'…' if len(p.pages) > 4 else ''})" if p.pages else ""
        tried = f" [targeted {p.attempts} time(s) before]" if p.attempts else ""
        return f"S{p.severity} {p.level} {p.key}: {p.detail}{where}{tried}"

    lines = [f"Round {round_no}. Fix these problems:"]
    lines += [f"{n}. {line(p)}" for n, p in enumerate(targets, 1)]
    if others:
        lines += ["", "The rest of the list, less severe (context; fix one only if it shares a cause):"]
        lines += [f"- {line(p)}" for p in others[:25]]
        if len(others) > 25:
            lines.append(f"- … and {len(others) - 25} more")
    if parked:
        lines += ["", "Set aside, don't retry:"] + [f"- {p.key}: {p.note}" for p in parked[:15]]
    for title, text in evidence:
        lines += ["", f"== {title} ==", text]
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
    for label, path in images:
        content += [{"type": "text", "text": label}, image_block(path)]
    return content


# Lookup answers longer than this are cut (a formatting search can run to several KB).
_LOOKUP_LIMIT = 6000


def make_tools(
    files: ReportFiles,
    page: str | None,
    validate: Callable[[], list[str]],
    run_checks: Callable[[], str],
    model: ModelFiles | None = None,
    validate_model: Callable[[], tuple[list[str], str | None]] | None = None,
    try_in_desktop: Callable[[], str] | None = None,
) -> list:
    """The agent's tools. Reads and writes default to ``page`` when given; in a round, which spans
    pages, every call names its page. Every report save is followed by
    ``validate`` and every model save by ``validate_model`` (its errors, and a note when the
    model engine couldn't check the DAX); the errors are returned with the save. Refusals come
    back as text. Without ``model``, the agent has no model tools; with ``try_in_desktop`` (while
    Desktop refuses the project) it can open the project to see whether a change made it open.

    One lock serializes the tools: when the model asks for several tool calls in one message, the
    agent's tool node runs them on parallel threads, and two saves of one file would otherwise
    interleave.
    """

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

    def page_of(page_name: str | None) -> str:
        if page_name or page:
            return page_name or page or ""
        raise ReportFileError("say which page: page_name is required (list_pages lists them)")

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
        return files.read_page(page_of(page_name))

    def read_visual(visual: str, page_name: str | None = None) -> str:
        """A visual's visual.json; `visual` is its name, its title, or the Tableau sheet it shows.
        On your page unless `page_name` names another."""
        return files.read_visual(page_of(page_name), visual)

    def write_page(content: dict[str, Any], page_name: str | None = None) -> str:
        """Save a page's page.json: the whole file, as a JSON object, not a string (keep its
        "name"). Validated after saving."""
        return saved(files.write_page(page_of(page_name), content))

    def write_visual(visual: str, content: dict[str, Any], page_name: str | None = None) -> str:
        """Save a visual's visual.json: the whole file, as a JSON object, not a string (keep its
        "name"). A new `visual` name creates a visual, with that name in its JSON. Validated after
        saving."""
        return saved(files.write_visual(page_of(page_name), visual, content))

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

    def check_issues() -> str:
        """Re-run the checks on the files (derived checks, validators, untranslated calculations):
        which of the round's problems still fail, and what fails now that didn't."""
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
             lookup_visual_type, lookup_formatting, encode_literal, check_issues]
    if model is not None and validate_model is not None:
        tools += [list_model_objects, read_model_object, write_model_object, delete_model_object]
    if try_in_desktop is not None:
        tools.append(open_in_desktop)
    return [_strict_tool(guarded(fn)) for fn in tools]


def _strict_tool(fn: Callable[..., str]) -> Any:
    """A tool that refuses arguments it doesn't declare. By default they are dropped silently: a
    model that sent a visual's "annotations" beside its file, not in it, saved the file without
    them and never knew (DEVLOG 2026-12-07, refinement's cost)."""

    from langchain_core.tools import StructuredTool
    from langchain_core.tools.base import create_schema_from_function
    from pydantic import ConfigDict

    loose = create_schema_from_function(fn.__name__, fn)

    class Strict(loose):  # type: ignore[misc, valid-type]
        model_config = ConfigDict(extra="forbid")

    Strict.__name__ = loose.__name__
    return StructuredTool.from_function(fn, name=fn.__name__, description=fn.__doc__, args_schema=Strict)


def where_json_breaks(text: str, position: int, width: int = 60) -> str:
    """Where a JSON text stops parsing: its line and column, and the text around that point with a
    marker under it, so the writer can mend that spot instead of sending the same text again."""

    position = max(0, min(position, len(text)))
    line_start = text.rfind("\n", 0, position) + 1
    line_end = text.find("\n", position)
    line_end = len(text) if line_end == -1 else line_end
    start, end = max(line_start, position - width), min(line_end, position + width)
    excerpt = text[start:end].replace("\t", " ")
    line_no = text.count("\n", 0, position) + 1
    return f"line {line_no}, column {position - line_start + 1}:\n{excerpt}\n{' ' * (position - start)}^"


def invalid_call_reply(call: dict[str, Any]) -> str:
    """The answer to a tool call whose arguments aren't valid JSON: what's wrong, and where."""

    raw = call.get("args")
    raw = raw if isinstance(raw, str) else json.dumps(raw)
    try:
        json.loads(raw, strict=False)  # as LangChain parses them
        where = f"({call.get('error') or 'unreadable'})"
    except json.JSONDecodeError as exc:
        where = f"({exc.msg}) at {where_json_breaks(raw, exc.pos)}\n"
    return (f"Refused: the arguments of this {call.get('name') or 'tool'} call aren't valid JSON {where}"
            "Nothing was done; send the call again with valid JSON.")


def _answer_invalid_tool_calls() -> Any:
    """Agent middleware: a model message whose tool calls don't parse is answered, call by call,
    with where the JSON breaks. Without it the agent loop takes a message with no valid tool call
    for the final answer, and the round would end with no report."""

    from langchain.agents.middleware import AgentMiddleware, hook_config
    from langchain_core.messages import AIMessage, ToolMessage

    class AnswerInvalidToolCalls(AgentMiddleware):
        @hook_config(can_jump_to=["model"])
        def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
            messages = state["messages"]
            last = messages[-1] if messages else None
            if not isinstance(last, AIMessage):
                return None
            replies = [
                ToolMessage(content=invalid_call_reply(call), tool_call_id=call["id"], name=call.get("name"), status="error")
                for call in last.invalid_tool_calls if call.get("id")
            ]
            if not replies:
                return None
            # Valid calls in the same message run next, in the tool node; otherwise the model is asked again.
            return {"messages": replies} if last.tool_calls else {"messages": replies, "jump_to": "model"}

    return AnswerInvalidToolCalls()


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
        middleware=[ModelCallLimitMiddleware(run_limit=max_steps, exit_behavior="error"), _answer_invalid_tool_calls()],
    )
    with counting_usage() as counter:
        try:
            # A model call, its middleware hooks and its tool calls are several graph steps: the
            # budget, not LangGraph's recursion limit, must be what stops a long run.
            result = agent.invoke({"messages": [HumanMessage(content=brief)]}, {"recursion_limit": 6 * max_steps + 10})
            error = None
        except ModelCallLimitExceededError:
            error = f"stopped after {max_steps} model calls (budget)"
        except Exception as exc:  # noqa: BLE001 - provider errors and the like end this round, not the run
            error = provider_error_message(exc)
    if error is not None:
        return AgentRun(summary="", error=error, model_calls=counter.calls, usage=counter.usage)
    messages = result.get("messages", [])
    calls = sum(len(getattr(m, "tool_calls", []) or []) for m in messages if isinstance(m, AIMessage))
    final = next((m for m in reversed(messages) if isinstance(m, AIMessage) and not m.tool_calls), None)
    text = message_text(final) if final is not None else ""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    for prefix in ("CHANGED:", "NO CHANGE:"):
        if line.upper().startswith(prefix):
            line = line[len(prefix):].strip()
    return AgentRun(summary=line[:300], tool_calls=calls, text=text, model_calls=counter.calls, usage=counter.usage)
