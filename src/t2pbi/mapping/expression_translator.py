"""Translate Tableau calculated-field formulas into DAX, and judge the result.

These are the building blocks of the expression loop in the migration graph
(``translate_expressions`` -> ``validate_expressions`` -> repair). They hold no loop or retry
logic of their own: the graph decides when to translate, when to retry with feedback, and when to
give up.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIMeasure, PBIModel
from t2pbi.ir.tableau_ir import TableauCalculatedField, TableauWorkbook, strip_brackets
from t2pbi.llm import message_text, provider_error_message
from t2pbi.mapping.model_mapper import PARAMETERS_FOLDER, UNTRANSLATED_DAX
from t2pbi.mapping.quick_calcs import addressed_columns, dax_ref, sort_columns, window_columns
from t2pbi.validate import validate_dax

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\n?|\n?```$")
# Strips an accidental "MeasureName =" / "'My Measure' =" prefix. Deliberately excludes
# bracketed/quoted-value starts so it never eats a real DAX expression like "[a] = [b]", and a
# leading variable ("VAR x = ... RETURN ..."): stripping "VAR x =" left invalid DAX
# (account_management, 3 measures).
_LEADING_ASSIGN_RE = re.compile(r"^\s*(?![Vv][Aa][Rr]\s)'?[A-Za-z_][A-Za-z0-9_ ]*'?\s*=\s*")

EMPTY_RESPONSE_FEEDBACK = "The previous response was empty; return a valid DAX expression."
# The model answers BLANK() when it can't place a field the formula uses; most of the corpus's
# "empty" fallbacks were this (ev9: 26 of 27), reported as an empty response.
BLANK_RESPONSE_FEEDBACK = (
    "The previous response was BLANK(), which leaves the field empty in Power BI. Translate the "
    "formula: every field it references is in the schema, under its model name or in the list of "
    "Tableau field names. Return BLANK() again only for a construct DAX cannot express."
)

_SYSTEM_PROMPT = (
    "You are an expert in both Tableau calculation language and Power BI DAX. "
    "Translate a single Tableau calculated field into an equivalent DAX measure expression. "
    "Rules:\n"
    "- Return ONLY the DAX expression, no explanation, no 'Measure =' prefix, no code fences.\n"
    "- ALWAYS reference columns fully qualified as 'TableName'[ColumnName] using the exact "
    "names from the provided model schema. Never use a bare column name.\n"
    "- Only reference tables and columns that appear in the schema. If a field referenced by "
    "the Tableau formula is not in the schema, assume it is a column of the field's own table.\n"
    "- Preserve aggregation semantics. Tableau row-level vs aggregate context maps to DAX "
    "iterator vs aggregation functions.\n"
    "- A measure has no current row: every column (calculated columns included) must sit inside "
    "an aggregation (SUM, MAX, ...) or an iterator's row context (SUMX('T', ...), FILTER('T', ...)). "
    "Never compare or return a bare column at the top level or in a CALCULATE filter value. A field "
    "the formula compares with an aggregate (ATTR([x]), or a single-valued field like a date "
    "computed for the whole table) is MAX('T'[x]).\n"
    "- Translate LOD expressions ({FIXED}/{INCLUDE}/{EXCLUDE}) using CALCULATE + ALLEXCEPT/"
    "ALL/VALUES as appropriate.\n"
    "- Tableau table calculations (INDEX, FIRST, LAST, LOOKUP, RUNNING_*, WINDOW_*, RANK*, TOTAL) "
    "compute across the marks of a view. When the prompt says which columns the view computes "
    "them along, use DAX window functions over R = ALLSELECTED(those columns), ordered as the "
    "prompt says (by the columns, or ADDCOLUMNS(R, \"@v\", [Measure]) ordered by [@v] when the "
    "view sorts by a measure):\n"
    "  INDEX() -> ROWNUMBER(R, ORDERBY(...)); FIRST() = 0 -> ROWNUMBER(R, ORDERBY(...)) = 1; "
    "LAST() = 0 -> ROWNUMBER(R, ORDERBY(...)) = COUNTROWS(R)\n"
    "  LOOKUP(x, -n) -> CALCULATE(x, OFFSET(-n, R, ORDERBY(...)))\n"
    "  RUNNING_SUM(x) -> SUMX(WINDOW(1, ABS, 0, REL, R, ORDERBY(...)), x); RUNNING_AVG/MIN/MAX "
    "likewise with AVERAGEX/MINX/MAXX\n"
    "  WINDOW_SUM/AVG/MIN/MAX(x) -> SUMX/AVERAGEX/MINX/MAXX(R, x); TOTAL(x) -> CALCULATE(x, R)\n"
    "  RANK(x) -> RANK(SKIP, R, ORDERBY(x, DESC)); RANK_DENSE(x) -> RANK(DENSE, R, ORDERBY(x, DESC)): "
    "a rank always orders by its argument x, never by the view's order of the marks\n"
    "  x is evaluated per row of R, so write a measure or CALCULATE(aggregation) there, never a "
    "bare column. Only the positional ones (INDEX, FIRST, LAST, LOOKUP, PREVIOUS_VALUE, RUNNING_*, "
    "RANK*) are wrapped in IF(ISINSCOPE(<the last of those columns>), ..., BLANK()): a total row "
    "has no current row to number or offset. Never wrap TOTAL or WINDOW_*: they have a value at a "
    "total too, and a visual that doesn't group by that column would show nothing. Without such "
    "columns, translate what the formula computes over the whole selection.\n"
    "- If a construct cannot be translated, return BLANK() and nothing else."
)

# A row-level Tableau calculation (no aggregation) becomes a calculated column: evaluated once per
# row of its table, so the rules for referencing and aggregating differ from a measure's.
_COLUMN_SYSTEM_PROMPT = (
    "You are an expert in both Tableau calculation language and Power BI DAX. "
    "Translate a single row-level Tableau calculated field into an equivalent DAX calculated "
    "column expression. It is evaluated once per row of the field's own table (row context).\n"
    "Rules:\n"
    "- Return ONLY the DAX expression, no explanation, no 'Column =' prefix, no code fences.\n"
    "- Reference columns of the field's own table as 'TableName'[ColumnName]: in a calculated "
    "column that is the current row's value. Never wrap them in SELECTEDVALUE, MAX, SUM or another "
    "aggregation unless the Tableau formula aggregates.\n"
    "- A column of another table: RELATED('Other'[Column]) when the other table is on the one "
    "side of a relationship.\n"
    "- Use the exact table and column names from the provided model schema. Other calculated "
    "fields listed in the schema are columns or measures too; reference them by name.\n"
    "- A FIXED LOD ({FIXED [d] : AGG([x])}) is CALCULATE(AGG('T'[x]), ALLEXCEPT('T', 'T'[d])); "
    "{AGG([x])} without dimensions is CALCULATE(AGG('T'[x]), ALL('T')).\n"
    "- Keep the result's data type: a Tableau boolean is TRUE()/FALSE(), a missing value (NULL, "
    "an IF without ELSE) is BLANK().\n"
    "- In a calculated column, VALUES('T'[c]) and ALL('T'[c]) are not filtered by the current row: "
    "they hold every value in the table. Only CALCULATE(..., ALLEXCEPT('T', 'T'[c])) narrows to "
    "the current row's c. So {FIXED [c] : SUM([x])} is CALCULATE(SUM('T'[x]), ALLEXCEPT('T', "
    "'T'[c])), never an iterator over VALUES at the top level.\n"
    "- Never group the field's own table (SUMMARIZE, GROUPBY or ADDCOLUMNS over 'T', ALL('T') or "
    "FILTER('T', ...)): the column would depend on every other calculated column of 'T' and Power "
    "BI refuses the model (circular dependency). For a nested LOD, iterate a named column inside "
    "the outer FIXED: {FIXED [c] : MAX({FIXED [c], [d] : SUM([x])})} is "
    "CALCULATE(MAXX(VALUES('T'[d]), CALCULATE(SUM('T'[x]))), ALLEXCEPT('T', 'T'[c])).\n"
    "- If a construct cannot be translated, return BLANK() and nothing else."
)


def translation_rules(row_level: bool) -> str:
    """The translator's rules for a measure (or, ``row_level``, a calculated column), for whoever
    translates the calculation next (the refinement agent): the same knowledge, without the
    answer format the translator's prompt asks for."""

    prompt = _COLUMN_SYSTEM_PROMPT if row_level else _SYSTEM_PROMPT
    rules = prompt.split("Rules:\n", 1)[1].splitlines()
    return "\n".join(line for line in rules if not line.startswith(("- Return ONLY", "- If a construct cannot")))


@dataclass(frozen=True)
class DaxCheck:
    """Verdict on one candidate DAX expression.

    ``rejections`` make the candidate unusable and are fed back to the LLM on repair (empty
    answer, unbalanced delimiters). ``reference_warnings`` are kept as report warnings only:
    Tableau formulas often reference source columns that never appear as workbook fields.
    """

    rejections: list[str] = field(default_factory=list)
    reference_warnings: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return not self.rejections


@dataclass(frozen=True)
class Translation:
    """One translation attempt: cleaned DAX, or None with the provider's error when the call failed."""

    dax: str | None
    error: str | None = None


def translate_calc(
    calc: TableauCalculatedField,
    owning_table: str | None,
    schema_context: str,
    chat_model: Any,
    feedback: list[str] | None = None,
    view_context: str | None = None,
) -> Translation:
    """Ask the chat model for one DAX expression.

    ``view_context``: for a table calculation, how the views that show it compute it
    (:func:`view_contexts`).

    Never raises: a provider failure comes back as ``Translation(None, error)`` so the migration
    continues, but the reason reaches the report instead of being swallowed.

    The schema goes in the system message, after the instructions: the same start for every field
    of a pass, which Azure reads from its cache. It reuses only a whole earlier prompt or the
    instructions at a request's start, never a shared beginning inside a message; with the schema
    in the field's own message, web traffic's 232 calls paid for its 9,500 tokens every time, at
    the cache-write rate (DEVLOG 2026-12-10).
    """

    from langchain_core.messages import HumanMessage, SystemMessage

    user = (
        f"Field name: {calc.display_name}\n"
        f"This field belongs to table: {owning_table or '(unknown)'}\n"
        f"Result data type: {calc.datatype.value}\n"
        f"Is LOD: {calc.is_lod}\n"
        f"Tableau formula:\n{calc.formula}"
    )
    if view_context:
        user += f"\n\n{view_context}"
    if feedback:
        user += "\n\nYour previous attempt was invalid: " + "; ".join(feedback) + "\nReturn corrected DAX."
    system = (_COLUMN_SYSTEM_PROMPT if calc.row_level else _SYSTEM_PROMPT) + (
        f"\n\nModel schema (tables and their columns):\n{schema_context}"
    )
    try:
        response = chat_model.invoke(
            [SystemMessage(content=system), HumanMessage(content=user)]
        )
    except Exception as exc:  # noqa: BLE001 - degrade gracefully on any provider error
        return Translation(None, provider_error_message(exc))
    return Translation(clean_dax(message_text(response) or None))


# Functions that compute across the marks of a view (Tableau table calculations).
_TABLE_CALC_CALL = re.compile(
    r"\b(?:INDEX|FIRST|LAST|LOOKUP|PREVIOUS_VALUE|RUNNING_\w+|WINDOW_\w+|RANK\w*|TOTAL|SIZE)\s*\(", re.IGNORECASE
)


# One calculation can be shown along a different column on each sheet (hr_attrition: a share of
# the total along 10 dimensions); the translation branches on each, so a view left out of the
# prompt shows blank (hospitality's "Top COUNT", 4 views, lost its room-type highlight at 3).
_MAX_VIEWS = 10


def view_contexts(workbook: TableauWorkbook, model: PBIModel) -> dict[str, str]:
    """For each table calculation the sheets show, how they compute it: the model columns it
    runs along and the order, as a sentence for the translation prompt. Keyed by the
    calculation's internal name.

    A table calculation's result depends on the view: INDEX() numbers the marks along the
    columns its sheet addresses (Tableau's "Compute using": Table down = the Rows dimensions,
    written ordering-type="Columns"; across = the Columns ones, "Rows"; or one named field), in
    the sheet's sort order. The formula
    alone doesn't say which, so without this the model answered BLANK() (17 of the corpus's 27
    fallbacks). DAX window functions need exactly these columns."""

    from t2pbi.mapping.visual_mapper import field_resolver  # visual_mapper imports this module

    resolve = field_resolver(workbook, model)
    sort_by = sort_columns(model)
    table_calcs = {strip_brackets(c.name) for ds in workbook.datasources for c in ds.calculated_fields
                   if _TABLE_CALC_CALL.search(c.formula or "")}
    found: dict[str, list[str]] = {}
    for ws in workbook.worksheets:
        refs = [*ws.rows, *ws.cols, *(e.field for e in ws.encodings), *(f.field for f in ws.filters),
                *ws.measure_names]
        for name in sorted({r.field for r in refs} & table_calcs):
            along = addressed_columns(ws, name, resolve)
            if not along:
                continue
            in_relation, ordered_by = window_columns(along, sort_by)
            text = "along " + ", ".join(dax_ref(f) for f in in_relation)
            sort = next((s for s in ws.sorts if s.by is not None and resolve(s.dimension) in along), None)
            by = resolve(sort.by) if sort is not None and sort.by is not None else None
            if sort is not None and by is not None:
                text += f", ordered by {dax_ref(by)} {'descending' if sort.direction == 'desc' else 'ascending'}"
            elif ordered_by == along:
                text += ", in that order, ascending"
            else:
                text += ", ordered by " + ", ".join(dax_ref(f) for f in ordered_by) + " ascending"
            if in_relation != along:
                # The model sorts a name column by another: a visual groups by both (window_columns).
                text += " (R = ALLSELECTED of all these columns: the model sorts " + ", ".join(
                    f"{dax_ref(c)} by {dax_ref(o)}" for c, o in zip(along, ordered_by, strict=True) if c != o
                ) + ", so a visual groups by both)"
            if text not in found.setdefault(name, []):
                found[name].append(text)
    return {
        name: "This is a Tableau table calculation. In the views that show it, Tableau computes it "
        + "; or ".join(texts[:_MAX_VIEWS]) + "."
        for name, texts in found.items()
    }


def check_dax(dax: str | None, model: PBIModel, own: str | None = None) -> DaxCheck:
    """Judge a candidate: reject empty/placeholder or syntactically broken DAX, and DAX that would
    make ``own`` (the ``"Table::Name"`` it is for) depend on itself."""

    if not dax:
        return DaxCheck(rejections=[EMPTY_RESPONSE_FEEDBACK])
    if dax == UNTRANSLATED_DAX:
        return DaxCheck(rejections=[BLANK_RESPONSE_FEEDBACK])
    issues = validate_dax(dax, model)
    rejections = [i.message for i in issues if i.kind == "delimiter"]
    cycle = dependency_cycle(own, dax, model) if own else None
    if cycle:
        rejections.append(
            "Circular dependency: " + " -> ".join(f"[{n}]" for n in cycle) + ". Power BI refuses the whole "
            f"model. [{cycle[0]}] is the field being defined: never reference it; use the columns or "
            "measures it is computed from."
        )
    if own and groups_own_table(own, dax, model):
        table = own.partition("::")[0]
        rejections.append(
            f"This calculated column groups its own table '{table}' (SUMMARIZE/GROUPBY/ADDCOLUMNS over the "
            f"whole table): it then depends on every calculated column of '{table}' and Power BI refuses "
            f"the model as a circular dependency. Iterate VALUES('{table}'[Column]) of a named column "
            f"inside CALCULATE(..., ALLEXCEPT('{table}', <the FIXED dimensions>)), which narrows it to "
            f"the current row's group: CALCULATE(MAXX(VALUES('{table}'[d]), CALCULATE(SUM('{table}'[x]))), "
            f"ALLEXCEPT('{table}', '{table}'[c]))."
        )
    if own and keeps_row_filters(own, dax, model):
        table = own.partition("::")[0]
        rejections.append(
            f"In a calculated column, CALCULATE filters every column of the current row of '{table}', and "
            f"ALL('{table}'[c]) removes only c's filter: the result is per row, and the column depends on "
            f"every other calculated column of '{table}' (a circular dependency Power BI refuses). Remove the "
            f"whole table's filters: ALL('{table}') for an LOD without dimensions ({{FIXED : MIN([x])}} is "
            f"CALCULATE(MIN('{table}'[x]), ALL('{table}'))), ALLEXCEPT('{table}', <the FIXED dimensions>) "
            "for one with dimensions."
        )
    bare = bare_columns_in_measure(own, dax, model) if own else []
    if bare:
        names = ", ".join(f"[{n}]" for n in bare)
        rejections.append(
            f"{names} {'is a column' if len(bare) == 1 else 'are columns'}, not a measure. A measure has no "
            "current row, so a bare column fails every visual that uses it (\"A single value for column ... "
            "cannot be determined\"). Write it as 'Table'[Column] inside an aggregation, as the Tableau "
            "formula aggregates it (SUM([x]) -> SUM('T'[x])), or inside an iterator's row context "
            "(SUMX('T', 'T'[x]), FILTER('T', 'T'[x] = ...))."
        )
    if day_before_month_start(dax):
        rejections.append(
            "DATE(YEAR(d), MONTH(d), DAY(d) - n) and DATE(y, m, 0) fail when the day falls before the 1st "
            "(Power BI: \"An argument of function 'DATE' has the wrong data type or the result is too large "
            "or too small\"; a day must be 1-31), and the whole column errors. Subtract from the date itself: "
            "a week start is 'T'[d] - WEEKDAY('T'[d], 1) + 1; the last day of a month is "
            "DATE(y, m + 1, 1) - 1 or EOMONTH(d, 0)."
        )
    reserved = reserved_variable_names(dax, model)
    if reserved:
        names = ", ".join(reserved)
        rejections.append(
            f"VAR {names}: Power BI refuses {'this variable name' if len(reserved) == 1 else 'these variable names'} "
            "(a DAX keyword or function name, or a table's name), and the whole expression fails to parse. "
            "Rename each variable to a word that is no keyword, function or table, used the same way "
            "everywhere it appears: VAR Value -> VAR LifetimeValue, VAR Date -> VAR OrderDay."
        )
    juxtaposed = juxtaposed_operands(dax)
    if juxtaposed:
        rejections.append(
            "Not valid DAX: one operand follows another with no operator or comma between them ("
            + "; ".join(f"'{j}'" for j in juxtaposed[:3]) + "). Return the expression alone, with nothing "
            "after it, and end every chain of VAR definitions with RETURN <expression>."
        )
    for table, name in row_counts_as_columns(dax, model):
        rejections.append(
            f"'{table}'[{name}] is no column: it is Tableau's count of the rows of a table "
            f"(COUNT([__tableau_internal_object_id__].[{name}])). Count the rows instead: "
            f"COUNTROWS('{table}'), or CALCULATE(COUNTROWS('{table}')) inside an iterator."
        )
    unrelated = related_without_relationship(own, dax, model) if own else []
    if unrelated:
        table = own.partition("::")[0]
        names = ", ".join(f"'{t}'" for t in unrelated)
        rejections.append(
            f"RELATED reads {names}, but no relationship leads there from '{table}': the column would hold "
            f"no data. Use a column of '{table}' itself (the field list maps each Tableau name to its "
            "table's own field), or, for a value the other table holds once, an aggregate of it: "
            "MAX('Other'[Column])."
        )
    in_predicate = measures_in_filter_predicates(dax, model)
    if in_predicate:
        names = ", ".join(f"[{n}]" for n in in_predicate)
        rejections.append(
            f"A CALCULATE filter written as a True/False condition can't use a measure ({names}): Power BI "
            "fails every visual that uses it (\"A function 'PLACEHOLDER' has been used in a True/False "
            "expression that is used as a table filter expression\"). Store the measure in a variable "
            "first: VAR y = [Current Year] RETURN CALCULATE(..., 'T'[Year] = y - 1)."
        )
    return DaxCheck(
        rejections=rejections,
        reference_warnings=[i.message for i in issues if i.kind == "reference"],
    )


_FILTER_CALL = re.compile(r"\bCALCULATE(?:TABLE)?\s*\(", re.IGNORECASE)
_KEEPFILTERS = re.compile(r"^\s*KEEPFILTERS\s*\(", re.IGNORECASE)
_PREDICATE = re.compile(r"<>|<=|>=|==|[=<>]|&&|\|\||\bIN\b", re.IGNORECASE)


def _arguments(dax: str, open_paren: int) -> tuple[list[str], list[str]]:
    """The arguments of the call whose ``(`` is at ``open_paren``: each as written, and each with
    its nested parentheses, strings and names blanked out (so what is left is its top level)."""

    args, tops, current, top = [], [], [], []
    depth, i = 0, open_paren + 1
    closers = {'"': '"', "'": "'", "[": "]"}
    while i < len(dax):
        ch = dax[i]
        if ch in closers:
            end = i + 1
            while end < len(dax):
                if dax[end] == closers[ch]:
                    if ch != "[" and dax[end + 1:end + 2] == ch or ch == "[" and dax[end + 1:end + 2] == "]":
                        end += 2
                        continue
                    break
                end += 1
            current.append(dax[i:end + 1])
            top.append(" " if depth else "_")
            i = end + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            args.append("".join(current))
            tops.append("".join(top))
            current, top = [], []
            i += 1
            continue
        current.append(ch)
        top.append(ch if depth == 0 and ch not in "()" else " ")
        i += 1
    args.append("".join(current))
    tops.append("".join(top))
    return args, tops


def measures_in_filter_predicates(dax: str, model: PBIModel) -> list[str]:
    """The measures that ``dax`` uses inside a CALCULATE/CALCULATETABLE filter argument written as a
    True/False condition (bare, or wrapped in KEEPFILTERS).

    DAX doesn't allow it ("Boolean filter expressions ... can't reference measures", CALCULATE on
    MS Learn). The model still loads, but every query that reaches the measure fails, and a visual
    built on it says "Something's wrong with one or more fields" (spend_analytics: KEEPFILTERS(
    'T'[Main Date: Year] = [Current Year] - 1))."""

    measures = {m.name for t in model.tables for m in t.measures}
    columns = {(t.name, c.name) for t in model.tables for c in t.columns}
    column_names = {name for _, name in columns}
    found: list[str] = []
    for call in _FILTER_CALL.finditer(dax):
        args, tops = _arguments(dax, call.end() - 1)
        for arg, top in zip(args[1:], tops[1:], strict=True):
            keep = _KEEPFILTERS.match(arg)
            if keep:
                inner, inner_tops = _arguments(arg, keep.end() - 1)
                arg, top = inner[0], inner_tops[0]
            if not _PREDICATE.search(top):
                continue
            arg = re.sub(r'"(?:[^"]|"")*"', '""', arg)
            for m in _QUALIFIED_REF.finditer(arg):
                table = (m.group(1) or "").replace("''", "'") or m.group(3)
                name = (m.group(2) or m.group(4)).replace("]]", "]")
                if name in measures and (table, name) not in columns and name not in found:
                    found.append(name)
            for name in re.findall(r"(?<!['\w\]])\[((?:[^\]]|\]\])+)\]", _QUALIFIED_REF.sub("", arg)):
                name = name.replace("]]", "]")
                if name in measures and name not in column_names and name not in found:
                    found.append(name)
    return found


_DATE_CALL = re.compile(r"\bDATE\s*\(", re.IGNORECASE)
_DAY_CALL = re.compile(r"\bDAY\s*\(", re.IGNORECASE)


def day_before_month_start(dax: str) -> bool:
    """Whether ``dax`` builds a date with DATE(..., ..., 0), or DATE(..., ..., DAY(x) - ...): a
    day computed by subtracting from a day of the month.

    DAX's DATE takes a day of 1-31 (MS Learn: "Negative integers are not supported"); the engine
    fails at least on 0, and every row of a calculated column with it errors, taking down each
    column and visual built on it (medical_device_sales: the week start DATE(YEAR(d), MONTH(d),
    DAY(d) - WEEKDAY(d, 1) + 1) is 0 when the week begins on the last day of the previous month;
    both inventory charts failed. sales_summary: Excel's last day of a quarter, DATE(y, 3 * q + 1,
    0)). Date arithmetic (d - WEEKDAY(d, 1) + 1, DATE(y, m + 1, 1) - 1) has no such limit."""

    for call in _DATE_CALL.finditer(dax):
        args, tops = _arguments(dax, call.end() - 1)
        if len(args) == 3 and (re.fullmatch(r"\s*0+\s*", args[2]) or _DAY_CALL.search(args[2]) and "-" in tops[2]):
            return True
    return False


# The names Power BI refuses as a VAR name: "Reserved keywords aren't allowed. Names of existing
# tables aren't allowed" (MS Learn, VAR). Microsoft publishes no DAX keyword list, so this one is
# Desktop's own answer (December 2026): each of INFO.FUNCTIONS(), plus the query keywords and type
# names, tried as EVALUATE VAR <name> = 2 RETURN ROW("x", <name> + 1). These 142 fail with a syntax
# error; the other 272 functions (FORMAT, INDEX, YEAR, MONTH, COALESCE, ...) are accepted.
_RESERVED_VAR_TEXT = """
ADDCOLUMNS ALL ALLEXCEPT ALLNOBLANKROW ALLSELECTED AND ASC AT AVERAGE AVERAGEA AVERAGEX AXIS BINARY
BLANK BOOLEAN BY CALCULATE CALCULATETABLE CALCULATION CLOSINGBALANCEMONTH CLOSINGBALANCEQUARTER
CLOSINGBALANCEYEAR COLUMN COLUMNS CONTAINS COUNT COUNTA COUNTAX COUNTBLANK COUNTROWS COUNTX
CROSSJOIN CUSTOMDATA DATATABLE DATE DATESBETWEEN DATESINPERIOD DATESMTD DATESQTD DATESYTD DEFINE
DENSE DENSIFY DESC DISTINCT DISTINCTCOUNT DIVIDE DOUBLE EARLIER EARLIEST ENDOFMONTH ENDOFQUARTER
ENDOFYEAR ERROR EVALUATE EXCEPT FALSE FILTER FIRSTDATE FIRSTNONBLANK GENERATE GENERATEALL GROUP
HASONEFILTER HASONEVALUE IF IN INTERSECT ISEMPTY ISFILTERED ISSUBTOTAL ITEM KEEPFILTERS LASTDATE
LASTNONBLANK LOG LOOKUPVALUE MAX MAXA MAXX MEASURE MEDIAN MIN MINA MINX MPARAMETER NEXTDAY NEXTMONTH
NEXTQUARTER NEXTYEAR NOT NULL OPENINGBALANCEMONTH OPENINGBALANCEQUARTER OPENINGBALANCEYEAR OR ORDER
PARALLELPERIOD PATH PATHCONTAINS PATHITEM PATHITEMREVERSE PATHLENGTH PREVIOUSDAY PREVIOUSMONTH
PREVIOUSQUARTER PREVIOUSYEAR RANK RANKX RELATED RELATEDTABLE RETURN ROLLUP ROLLUPGROUP ROW ROWS
SAMEPERIODLASTYEAR SHAPE SKIP START STARTOFMONTH STARTOFQUARTER STARTOFYEAR SUM SUMMARIZE SUMX
SWITCH TABLE TEXT TOPN TOTALMTD TOTALQTD TOTALYTD TRUE UNION USERELATIONSHIP USERNAME VALUE VALUES
VAR VISUAL WITH
"""
_RESERVED_VAR_NAMES = frozenset(_RESERVED_VAR_TEXT.split())
# A string literal, a 'quoted name' or a [bracketed name]: text in which VAR is not the keyword.
_QUOTED = re.compile(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'|\[(?:[^\]]|\]\])*\]')
_VAR_NAME = re.compile(r"\bVAR\s+([A-Za-z_]\w*)\s*=", re.IGNORECASE)


def reserved_variable_names(dax: str, model: PBIModel) -> list[str]:
    """The VAR names in ``dax`` that Power BI refuses: a reserved word, or a table's name.

    The whole expression then fails to parse, and every visual on it shows "Something's wrong with
    one or more fields" (spend_analytics: VAR Value = [Lifetime Sales (for Selected Vendor)] in a
    display measure; Desktop: "Failed to resolve name 'SYNTAXERROR'")."""

    tables = {t.name.upper() for t in model.tables}
    found: list[str] = []
    for match in _VAR_NAME.finditer(_QUOTED.sub(" ", dax)):
        name = match.group(1)
        if (name.upper() in _RESERVED_VAR_NAMES or name.upper() in tables) and name not in found:
            found.append(name)
    return found


def row_counts_as_columns(dax: str, model: PBIModel) -> list[tuple[str, str]]:
    """The ('Table', name) references in ``dax`` to Tableau's row count of a table, written as if
    it were a column of it.

    Tableau counts a table's rows as COUNT([__tableau_internal_object_id__].[<table>_<32 hex>]); no
    such column exists in the model, so the measure fails and so does every visual on it
    (call_center: COUNT('Call Center.csv'[Call Center.csv_F1154899...]) in "max calls received")."""

    columns = {(t.name, c.name) for t in model.tables for c in t.columns}
    found: list[tuple[str, str]] = []
    for quoted, name, bare_table, bare_name in _QUALIFIED_REF.findall(dax):
        table = quoted.replace("''", "'") if quoted else bare_table
        name = (name or bare_name).replace("]]", "]")
        if _ROW_COUNT_NAME.match(name) and (table, name) not in columns and (table, name) not in found:
            found.append((table, name))
    return found


_ROW_COUNT_NAME = re.compile(r"^.+_[0-9A-Fa-f]{32}$")

# DAX tokens, in the order tried: comments, then what can stand as an operand (a string, a
# 'quoted' or bare table with an optional [column], a [name], a number, a name), then the rest.
_DAX_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|--[^\n]*|/\*.*?\*/)
      | (?P<string>"(?:[^"]|"")*")
      | (?P<table>'(?:[^']|'')*'(?:\s*\[(?:[^\]]|\]\])*\])?)
      | (?P<bracket>\[(?:[^\]]|\]\])*\])
      | (?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
      | (?P<name>[A-Za-z_][\w.]*(?:\[(?:[^\]]|\]\])*\])?)
      | (?P<open>[({])
      | (?P<close>[)}])
      | (?P<other>\S)""",
    re.VERBOSE | re.DOTALL,
)
# Keywords that join operands (x IN {..}, VAR a = 1 RETURN a, x NOT IN {..}, ORDERBY(c, ASC)).
_DAX_JOINING_KEYWORDS = frozenset({"IN", "NOT", "VAR", "RETURN", "ASC", "DESC", "AND", "OR"})


def juxtaposed_operands(dax: str) -> list[str]:
    """Places in ``dax`` where one operand directly follows another, with no operator or comma
    between them (``0.0 ilaas``, ``[a] [b]``, ``SUM(x) 2``): never valid DAX. The model sometimes
    leaves a stray word after its answer (spend_analytics: ``0.0 ilaas`` for Tableau's AVG(0)); the
    delimiters balance, so nothing else caught it, and every visual on the measure failed."""

    found: list[str] = []
    previous: tuple[str, str] | None = None  # (kind, text) of the last token that wasn't a comment
    tokens = [m for m in _DAX_TOKEN.finditer(dax) if m.lastgroup != "comment"]
    for i, match in enumerate(tokens):
        kind, text = match.lastgroup or "other", match.group()
        keyword = kind == "name" and text.upper() in _DAX_JOINING_KEYWORDS  # RETURN (...) is no call
        is_call = (kind == "name" and not keyword and "[" not in text
                   and i + 1 < len(tokens) and tokens[i + 1].group() == "(")
        starts = kind in ("string", "table", "bracket", "number", "open") or (kind == "name" and not keyword)
        if starts and kind != "open" or is_call:
            if previous and previous[0] in ("string", "table", "bracket", "number", "name", "close"):
                found.append(f"{previous[1]} {text}")
        elif kind == "open" and previous and previous[0] in ("string", "table", "bracket", "number", "close"):
            # "(" right after a call's name is its argument list; after another operand it's a stray.
            found.append(f"{previous[1]} {text}")
        if keyword or kind == "other" or is_call:
            previous = ("operator", text)
        else:
            previous = (kind, text)
    return found


_RELATED_CALL = re.compile(r"\bRELATED\s*\(\s*(?:'((?:[^']|'')+)'|([A-Za-z_]\w*))\s*\[", re.IGNORECASE)


def related_without_relationship(own: str, dax: str, model: PBIModel) -> list[str]:
    """The tables a calculated column ``own`` ("Table::Name") reads with RELATED although no
    relationship leads there from its table.

    RELATED follows many-to-one relationships from the row's table; without one the column's
    expression fails, it holds no data, and every visual on it shows "Something's wrong"
    (sales_summary: RELATED('Salesforce'[Today]) in Quota, two tables Tableau blends but the model
    doesn't relate)."""

    table_name, _, name = own.partition("::")
    table = next((t for t in model.tables if t.name == table_name), None)
    if table is None or not any(c.name == name for c in table.columns):
        return []  # a measure: RELATED there runs in an iterator's row context, of any table
    reachable, frontier = {table_name}, [table_name]
    while frontier:
        current = frontier.pop()
        for rel in model.relationships:
            if rel.is_active and rel.from_table == current and rel.to_table not in reachable:
                reachable.add(rel.to_table)
                frontier.append(rel.to_table)
    missing: list[str] = []
    for call in _RELATED_CALL.finditer(dax):
        other = call.group(1).replace("''", "'") if call.group(1) is not None else call.group(2)
        if other not in reachable and other not in missing:
            missing.append(other)
    return missing


def bare_columns_in_measure(own: str, dax: str, model: PBIModel) -> list[str]:
    """The model columns that ``dax``, for the measure ``own`` ("Table::Name"), references bare,
    as ``[Name]`` with no table, where the model has no measure of that name.

    The model loads, but a query that reaches the measure fails ("A single value for column ...
    cannot be determined") unless an iterator over the measure's own table happens to give it a
    row. The LLM writes this when it drops the Tableau aggregation: SUM([Weekly Profits - Current])
    became [Weekly Profits - Current] (superstore_business, 4 measures; medical_device_sales, the
    "+ve" tooltips; no visual using them showed data). The prompt already forbids bare columns.
    A name the expression defines itself ("@v", an ADDCOLUMNS column) is not a model column."""

    table, _, name = own.partition("::")
    if not any(t.name == table and m.name == name for t in model.tables for m in t.measures):
        return []
    measures = {m.name for t in model.tables for m in t.measures}
    columns = {c.name for t in model.tables for c in t.columns}
    defined = {s.replace('""', '"') for s in re.findall(r'"((?:[^"]|"")*)"', dax)}
    text = _QUALIFIED_REF.sub("", re.sub(r'"(?:[^"]|"")*"', '""', dax))
    found: list[str] = []
    for ref in re.findall(r"(?<!['\w\]])\[((?:[^\]]|\]\])+)\]", text):
        ref = ref.replace("]]", "]")
        if ref in columns and ref not in measures and ref not in defined and ref not in found:
            found.append(ref)
    return found


def _references(dax: str, model: PBIModel, home: str) -> set[tuple[str, str]]:
    """The measures and calculated columns ``dax`` (an expression of table ``home``) uses, as
    (table, name). A bare ``[Name]`` is a measure, or a column of ``home`` in row context."""

    measures = {m.name: t.name for t in model.tables for m in t.measures}
    calculated = {(t.name, c.name) for t in model.tables for c in t.columns if c.expression is not None}
    found: set[tuple[str, str]] = set()
    for m in _QUALIFIED_REF.finditer(dax):
        table = (m.group(1) or "").replace("''", "'") or m.group(3)
        name = (m.group(2) or m.group(4)).replace("]]", "]")
        if (table, name) in calculated:
            found.add((table, name))
        elif name in measures:
            found.add((measures[name], name))
    for name in re.findall(r"(?<!['\w\]])\[((?:[^\]]|\]\])+)\]", _QUALIFIED_REF.sub("", dax)):
        name = name.replace("]]", "]")
        if name in measures:
            found.add((measures[name], name))
        elif (home, name) in calculated:
            found.add((home, name))
    return found


_GROUPING = re.compile(r"\b(?:SUMMARIZE|SUMMARIZECOLUMNS|GROUPBY|ADDCOLUMNS)\s*\(", re.IGNORECASE)


def groups_own_table(own: str, dax: str, model: PBIModel) -> bool:
    """Whether ``dax``, for the calculated column ``own`` ("Table::Name"), groups its whole table.

    The engine then makes the column depend on all the table's columns, calculated ones included,
    so with another calculated column that leads back to it Desktop refuses the model ("Issues
    were found ... circular dependency"; medical_device_sales: SUMMARIZE(ADDCOLUMNS(FILTER(ALL('T'),
    ...)))). Iterating VALUES of named columns keeps the dependencies to those columns."""

    table, _, name = own.partition("::")
    is_column = any(t.name == table and c.name == name and c.expression is not None
                    for t in model.tables for c in t.columns)
    if not is_column or not _GROUPING.search(dax):
        return False
    whole_table = re.compile(r"'" + re.escape(table.replace("'", "''")) + r"'(?!\s*\[)")
    return bool(whole_table.search(dax))


_CALCULATE = re.compile(r"\bCALCULATE(?:TABLE)?\s*\(", re.IGNORECASE)


def keeps_row_filters(own: str, dax: str, model: PBIModel) -> bool:
    """Whether ``dax``, for the calculated column ``own`` ("Table::Name"), removes the filter of
    a column of its own table inside CALCULATE but never the whole table's.

    In a calculated column CALCULATE turns the current row into filters on every column of the
    table, so ALL('T'[c]) frees only c: the result is per row, not over the table, and the column
    depends on every other calculated column of 'T'. With one computed from it, Desktop refuses
    the model (spend_analytics: {fixed: min([Date])} written as CALCULATE(MIN('T'[Date]),
    ALL('T'[Date])), with "Days between First and Last Event" computed from it)."""

    table, _, name = own.partition("::")
    is_column = any(t.name == table and c.name == name and c.expression is not None
                    for t in model.tables for c in t.columns)
    if not is_column or not _CALCULATE.search(dax):
        return False
    quoted = re.escape("'" + table.replace("'", "''") + "'")
    removes = r"\b(?:ALL|REMOVEFILTERS|ALLNOBLANKROW)\s*\(\s*" + quoted
    whole = re.search(removes + r"\s*\)|\bALLEXCEPT\s*\(\s*" + quoted, dax, re.IGNORECASE)
    return not whole and bool(re.search(removes + r"\s*\[", dax, re.IGNORECASE))


def dependency_cycle(own: str, dax: str, model: PBIModel) -> list[str] | None:
    """The names along a cycle back to ``own`` (``"Table::Name"``) if it got ``dax``, else None.

    Desktop refuses a project with a measure or calculated column that depends on itself ("Issues
    were found ... A circular dependency was detected", web_traffic: a measure the model wrote as
    a column of its own name), so it would never open."""

    table, _, name = own.partition("::")
    start = (table, name)
    expressions = {(t.name, o.name): o.expression for t in model.tables
                   for o in [*t.measures, *t.columns] if o.expression}
    path: dict[tuple[str, str], tuple[str, str] | None] = {start: None}
    queue = [start]
    while queue:
        node = queue.pop(0)
        expression = dax if node == start else expressions.get(node) or ""
        for ref in _references(expression, model, node[0]):
            if ref == start:
                names = [node[1]]
                while (parent := path[node]) is not None:
                    names.append(parent[1])
                    node = parent
                return [name, *reversed(names[:-1]), name] if len(names) > 1 else [name, name]
            if ref not in path:
                path[ref] = node
                queue.append(ref)
    return None


def schema_context(
    model: PBIModel,
    display_names: dict[str, str] | None = None,
    ambiguous: dict[str, dict[str, str]] | None = None,
) -> str:
    """Render a compact 'Table: [col1], [col2] ...' listing for prompt grounding.

    Tableau formulas reference fields by internal name (``[job_ads]``, ``[Calculation_1862…]``)
    while the model's columns and measures carry the names Tableau shows, so the names that
    differ are listed too (``TableauWorkbook.display_names``). ``ambiguous``: internal names
    each datasource shows differently (``TableauWorkbook.ambiguous_names``), listed per table, as
    a formula means its own datasource's field. With one name for all, sales_summary's Quota
    calculation read [Today] as Salesforce's and wrote RELATED('Salesforce'[Today]) with no
    relationship: the column held no data and its visual failed."""

    lines: list[str] = []
    for table in model.tables:
        cols = ", ".join(f"[{c.name}]" for c in table.columns)
        lines.append(f"'{table.name}': {cols}")
    # Other calculations that are measures: without them the model writes MAX('T'[Measure]),
    # which the engine refuses.
    measures = [m.name for t in model.tables for m in t.measures if m.display_folder != PARAMETERS_FOLDER]
    if measures:
        lines.append(
            "Measures (already aggregated; reference them as [Name], never as 'Table'[Name] and "
            "never inside SUM/MAX/MIN/AVERAGE/SELECTEDVALUE): " + ", ".join(f"[{m}]" for m in measures)
        )
    parameters = [m.name for t in model.tables for m in t.measures if m.display_folder == PARAMETERS_FOLDER]
    if parameters:
        lines.append(
            "Tableau parameters ([Parameters].[...] in the formulas) are measures holding the "
            "parameter's value; reference them as [Name], never as a column: "
            + ", ".join(f"[{p}]" for p in parameters)
        )
    tables_of: dict[str, list[str]] = {}
    for table in model.tables:
        if table.source_datasource:
            tables_of.setdefault(table.source_datasource, []).append(table.name)
    per_table: dict[str, str] = {}
    for internal, by_ds in (ambiguous or {}).items():
        placed = [f"[{shown}] in a formula of '{table}'" for ds, shown in by_ds.items() for table in tables_of.get(ds, [])]
        if len(placed) > 1:
            per_table[internal] = ", ".join(placed)
    if display_names or per_table:
        lines.append("Field names in the Tableau formulas -> their names in this model:")
        lines += [f"[{internal}] -> [{shown}]" for internal, shown in (display_names or {}).items()
                  if internal not in per_table]
        lines += [f"[{internal}] -> {placed}" for internal, placed in per_table.items()]
    return "\n".join(lines)


_QUALIFIED_REF = re.compile(r"'((?:[^']|'')+)'\[((?:[^\]]|\]\])+)\]|\b([A-Za-z_]\w*)\[((?:[^\]]|\]\])+)\]")
# Functions that take a column: given a measure, the engine refuses the query ("Column 'X' in
# table 'T' cannot be found"). A measure is already aggregated in the filter context.
_COLUMN_WRAPPER = r"\b(?:SUM|MIN|MAX|AVERAGE|SELECTEDVALUE)\s*\(\s*\[{name}\]\s*\)"


_SWITCH = re.compile(r"\bSWITCH\s*\(", re.IGNORECASE)
_BLANK = re.compile(r"\bBLANK\s*\(\s*\)", re.IGNORECASE)


def typed_column_dax(dax: str, target: PBIColumn | PBIMeasure) -> str:
    """``dax`` for ``target``, typed when it is a text calculated column whose SWITCH has a
    BLANK() result.

    The engine can type such a SWITCH as Variant, and "Columns do not support the Variant data
    type": the column holds no data and every visual filtering on it fails ("Something's wrong
    with one or more filters"; web_traffic's SWITCH([Performance Scope], "CM_vs_PM", ..., "NONE",
    BLANK(), BLANK()), on a parameter fixed at one value). CONVERT(..., STRING) types it and keeps
    a blank blank (checked in Desktop with query-scoped columns). Text only: converting to a
    declared number type could round a value the Tableau type understated."""

    if (isinstance(target, PBIColumn) and target.data_type is PBIDataType.STRING
            and _SWITCH.search(dax) and _BLANK.search(dax) and not dax.lstrip().upper().startswith("CONVERT(")):
        return f"CONVERT({dax}, STRING)"
    return dax


def fix_measure_references(dax: str | None, model: PBIModel) -> str | None:
    """Reference measures as measures in a translated expression.

    The model often writes a measure the formula uses like a column: ``'T'[Total Spend]`` with
    the wrong table, or ``MAX('T'[Total Spend])``. Both fail in the engine, and every visual
    using the result shows "Something's wrong" (spend_analytics: 25 measures, 14 visuals). A
    reference to a measure (not to a column of the table named) becomes ``[Total Spend]``,
    unwrapped: a bare ``[Name]`` resolves to the measure, whose name is unique in the model."""

    if not dax:
        return dax
    columns = {t.name: {c.name for c in t.columns} for t in model.tables}
    home = {m.name: t.name for t in model.tables for m in t.measures}

    def unqualify(m: re.Match) -> str:
        table = (m.group(1) or "").replace("''", "'") or m.group(3)
        name = (m.group(2) or m.group(4)).replace("]]", "]")
        if name in home and name not in columns.get(table, set()):
            return "[" + name.replace("]", "]]") + "]"
        return m.group()

    dax = _QUALIFIED_REF.sub(unqualify, dax)
    for name in home:
        if f"[{name}]" in dax.replace("]]", "]"):
            escaped = re.escape(name.replace("]", "]]"))
            dax = re.sub(_COLUMN_WRAPPER.format(name=escaped), f"[{name.replace(']', ']]')}]", dax, flags=re.IGNORECASE)
    return dax


def clean_dax(raw: str | None) -> str | None:
    """Normalize raw model output into a bare DAX expression.

    Removes Markdown code fences and an accidental measure-name assignment prefix that models
    sometimes emit despite instructions.
    """

    if raw is None:
        return None
    text = raw.strip()
    text = _FENCE_RE.sub("", text).strip()
    text = _LEADING_ASSIGN_RE.sub("", text).strip()
    return text or None
