"""Tableau KPI text blocks -> card measures.

A Tableau KPI sheet has nothing on Rows or Columns: its marks' customized label lays the numbers
out as text, with field inserts (superstore_business "Total Sales"):

    Sales
    <Weekly Sales - Black><Icon - Black><Weekly Sales - Blue><Icon - Blue>
    Previous 7 days: <SUM(Weekly Sales - Previous)>  (<Weekly Sales - % Change>)

Power BI's card has the same parts: a label (the heading), a callout value and reference labels.
Bound field by field, the card drew a row of six tiny tiles instead. Each line with inserts becomes
a text measure, the line's static text and its inserts joined (a number formatted with its own
format string): the first such line the callout, the rest the reference.
"""

from __future__ import annotations

from dataclasses import dataclass

from t2pbi.ir.powerbi_ir import FieldKind, PBIFieldRef, PBIMeasure, PBIModel
from t2pbi.ir.tableau_ir import TableauFieldRef, TableauWorkbook, TableauWorksheet

_DAX_AGGREGATE = {0: "SUM", 1: "AVERAGE", 2: "DISTINCTCOUNT", 3: "MIN", 4: "MAX", 5: "COUNT", 6: "MEDIAN"}


def callout_name(sheet: str) -> str:
    return f"{sheet} (callout)"


def reference_name(sheet: str) -> str:
    return f"{sheet} (reference)"


@dataclass
class KpiLabel:
    heading: str | None
    callout: list[str | TableauFieldRef]
    reference: list[str | TableauFieldRef]


def split_label(ws: TableauWorksheet) -> KpiLabel | None:
    """A KPI sheet's label as heading, callout line and reference lines, or None when the sheet
    isn't a KPI text block (a field on Rows/Columns, or no field in the label)."""

    if ws.rows or ws.cols or not ws.label or ws.mark_class not in ("Text", "Automatic"):
        return None
    lines = ws.label
    data = [i for i, line in enumerate(lines) if any(isinstance(p, TableauFieldRef) for p in line)]
    # One field is a card of its own already; a text measure would only lose its number type.
    if sum(isinstance(p, TableauFieldRef) for line in lines for p in line) < 2:
        return None
    first = data[0]
    heading = " ".join("".join(p for p in line if isinstance(p, str)).strip() for line in lines[:first]) or None
    reference: list[str | TableauFieldRef] = []
    for line in lines[first + 1:]:
        reference.extend([" "] if reference else [])
        reference.extend(line)
    return KpiLabel(heading=heading, callout=lines[first], reference=reference)


def add_label_measures(workbook: TableauWorkbook, model: PBIModel) -> None:
    """Add a callout and a reference measure for each KPI sheet, in the table of its first field.
    A field that doesn't resolve leaves the sheet as it was."""

    from t2pbi.mapping.visual_mapper import _lookups, _resolve_field

    column_table, measure_table, display_names = _lookups(workbook, model)
    tables = {t.name: t for t in model.tables}
    formats = {(t.name, f.name): f.format_string for t in model.tables for f in [*t.columns, *t.measures]}
    taken = {m.name.casefold() for t in model.tables for m in t.measures} | {
        c.name.casefold() for t in model.tables for c in t.columns}

    def dax(parts: list[str | TableauFieldRef]) -> tuple[str, str] | None:
        pieces: list[str] = []
        home: str | None = None
        for part in parts:
            if isinstance(part, str):
                if part:
                    pieces.append('"' + part.replace('"', '""') + '"')
                continue
            field = _resolve_field(part, column_table, measure_table, display_names)
            # A dimension in the label is a header per member (hr "Education Header"), no KPI.
            if field is None or field.kind is FieldKind.COLUMN:
                return None
            home = home or field.entity
            pieces.append(_value(field, formats.get((field.entity, field.property))))
        return (" & ".join(pieces), home) if pieces and home else None

    for ws in workbook.worksheets:
        label = split_label(ws)
        if label is None or callout_name(ws.name).casefold() in taken:
            continue
        callout = dax(label.callout)
        reference = dax(label.reference) if label.reference else None
        if callout is None or (label.reference and reference is None):
            continue
        table = tables[callout[1]]
        table.measures.append(PBIMeasure(name=callout_name(ws.name), expression=callout[0]))
        if reference is not None:
            table.measures.append(PBIMeasure(name=reference_name(ws.name), expression=reference[0]))
        taken |= {callout_name(ws.name).casefold(), reference_name(ws.name).casefold()}


def _value(field: PBIFieldRef, fmt: str | None) -> str:
    column = f"'{field.entity.replace(chr(39), chr(39) * 2)}'[{field.property.replace(']', ']]')}]"
    if field.kind is FieldKind.MEASURE:
        value = f"[{field.property.replace(']', ']]')}]"
    elif field.kind is FieldKind.AGGREGATION:
        value = f"{_DAX_AGGREGATE.get(field.function, 'SUM')}({column})"
    else:
        value = f"SELECTEDVALUE({column})"
    return f'FORMAT({value}, "{fmt.replace(chr(34), chr(34) * 2)}")' if fmt else value
