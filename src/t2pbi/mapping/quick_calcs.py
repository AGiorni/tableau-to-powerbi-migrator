"""Tableau quick table calculations on a shelf, as measures.

A field on a shelf can carry a quick table calculation: percent of total (``pcto``), running
total (``cum``), difference (``diff``) or percent difference (``pcdf``) from the previous mark.
Tableau computes it across the marks of the view, along the columns the sheet addresses (its
"Compute using"). Bound as the plain aggregate, the visual shows counts where Tableau shows
percentages (call_center: calls by channel 32.30% / 25.06% / 22.68% / 19.96%). Each becomes a
measure of its own, written deterministically with DAX window functions over those columns.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from t2pbi.ir.powerbi_ir import FieldKind, PBIFieldRef
from t2pbi.ir.tableau_ir import TableauFieldRef, TableauWorksheet

Resolver = Callable[[TableauFieldRef], "PBIFieldRef | None"]

# Quick calculation code -> (name suffix, format string).
QUICK_CALCS: dict[str, tuple[str, str | None]] = {
    "pcto": ("% of Total", "0.0%"),
    "pcdf": ("% Difference", "0.0%"),
    "diff": ("Difference", None),
    "cum": ("Running Total", None),
}
_DAX_AGGREGATION = {0: "SUM", 1: "AVERAGE", 2: "DISTINCTCOUNT", 3: "MIN", 4: "MAX", 5: "COUNT", 6: "MEDIAN"}
_AGGREGATION_LABEL = {0: "Sum", 1: "Average", 2: "Count (Distinct)", 3: "Min", 4: "Max", 5: "Count", 6: "Median"}


@dataclass(frozen=True)
class QuickCalc:
    """The measure a quick table calculation becomes."""

    table: str
    name: str
    dax: str
    format_string: str | None


def dax_ref(field: PBIFieldRef) -> str:
    """A resolved field as DAX: [Measure], 'T'[Column], or AGG('T'[Column])."""

    if field.kind is FieldKind.MEASURE:
        return "[" + field.property.replace("]", "]]") + "]"
    column = "'" + field.entity.replace("'", "''") + "'[" + field.property.replace("]", "]]") + "]"
    if field.kind is FieldKind.AGGREGATION:
        return f"{_DAX_AGGREGATION.get(field.function or 0, 'SUM')}({column})"
    return column


def addressed_columns(ws: TableauWorksheet, column: str, resolve: Resolver, default: str = "Rows") -> list[PBIFieldRef]:
    """The model columns sheet ``ws`` computes the table calculation on ``column`` along.

    Tableau writes the direction of travel: ordering-type "Columns" is Table (down), along the
    Rows dimensions; "Rows" is Table (across), along the Columns dimensions; "Field" is one
    named field; "Pane" is Pane (across), the innermost Columns field; anything else (Table,
    Cell) is taken as every dimension of the view.
    ``default``: the addressing when the sheet doesn't state one (Tableau's Table (across))."""

    address = next((a for a in ws.table_calcs if a.column == column), None)
    ordering = address.ordering if address is not None else default
    if ordering == "Field" and address is not None and address.field is not None:
        refs = [address.field]
    elif ordering == "Columns":
        refs = ws.rows
    elif ordering == "Rows":
        refs = ws.cols
    else:
        refs = [*ws.rows, *ws.cols]
    if ordering == "Pane":
        # Pane (across): along the innermost Columns header only, restarting at each outer one
        # (sales_growth: a running total per year, Year > Quarter on Columns). The outer headers
        # stay in the visual's filter context, so a window over the inner column restarts there.
        return (_columns(ws.cols, resolve) or _columns(ws.rows, resolve))[-1:]
    return _columns(refs, resolve)


def _columns(refs: list[TableauFieldRef], resolve: Resolver) -> list[PBIFieldRef]:
    """The model columns ``refs`` resolve to, each once, in shelf order."""

    along: list[PBIFieldRef] = []
    for ref in refs:
        field = resolve(ref)
        if field is not None and field.kind is FieldKind.COLUMN and field not in along:
            along.append(field)
    return along


def quick_calc(ws: TableauWorksheet, ref: TableauFieldRef, resolve: Resolver) -> QuickCalc | None:
    """The measure for ``ref``'s quick table calculation on sheet ``ws``, or None when there is
    none or it can't be written (a running total or difference with nothing to order by)."""

    kind = ref.table_calc
    if kind not in QUICK_CALCS:
        return None
    base = resolve(ref.model_copy(update={"table_calc": None}))
    if base is None or base.kind is FieldKind.COLUMN:
        return None
    # A column of another table (a blended datasource: account_management's "Registered?") doesn't
    # filter the base, so the percentage would read 100% everywhere: only the base's own table.
    along = [c for c in addressed_columns(ws, ref.field, resolve) if c.entity == base.entity]
    b = dax_ref(base)
    suffix, format_string = QUICK_CALCS[kind]
    if along:
        suffix += " along " + ", ".join(c.property for c in along)
    if kind == "pcto":
        scope = ", ".join(dax_ref(c) for c in along)
        dax = f"DIVIDE({b}, CALCULATE({b}, ALLSELECTED({scope})))"
    elif not along:
        return None
    else:
        columns = ", ".join(dax_ref(c) for c in along)
        # ORDERBY takes (column, order) pairs: a bare second column is read as the first one's
        # order, and the engine fails the query ("Unexpected value for ORDER argument").
        relation = f"ALLSELECTED({columns})"
        order = "ORDERBY(" + ", ".join(f"{dax_ref(c)}, ASC" for c in along) + ")"
        if kind == "cum":
            body = f"SUMX(WINDOW(1, ABS, 0, REL, {relation}, {order}), CALCULATE({b}))"
        else:
            previous = f"CALCULATE({b}, OFFSET(-1, {relation}, {order}))"
            change = "DIVIDE(cur - prev, ABS(prev))" if kind == "pcdf" else "IF(NOT ISBLANK(prev), cur - prev)"
            body = f"VAR cur = {b} VAR prev = {previous} RETURN {change}"
        # A total row has no current mark to run along or compare with.
        dax = f"IF(ISINSCOPE({dax_ref(along[-1])}), {body})"
    return QuickCalc(table=base.entity, name=f"{_label(base)} ({suffix})", dax=dax, format_string=format_string)


def _label(field: PBIFieldRef) -> str:
    if field.kind is FieldKind.AGGREGATION:
        return f"{_AGGREGATION_LABEL.get(field.function or 0, 'Sum')} of {field.property}"
    return field.property
