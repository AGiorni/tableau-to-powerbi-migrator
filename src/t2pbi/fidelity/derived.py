"""Expectations derived from the Tableau workbook itself, for workbooks nobody wrote an oracle for.

At run time a customer's workbook has no hand-reviewed ``samples/<workbook>/expected.toml``; this builds
the checkable part of one straight from the Tableau IR, so the structural scorer can tell the
refinement agent what's missing. It states **coverage**, never the mapper's choices:

- every field on the sheet's shelves and encodings (rows, columns, colour, size, text, label,
  tooltip; detail too on maps), with its aggregation or date level, must appear in the visual;
- the title Tableau displays (static part); whether the sheet is a viz-in-tooltip, and then which
  sheets' tooltips show it (their visuals must link to it); its sort;
- for dashboards, the sheets they show and the slicers for their filter cards;
- where the sheet is seen: a sheet shown on a dashboard, hidden in Tableau or not, is a part of
  that dashboard, so it's expected only as a visual on the dashboard's page, not as a page.

It never states a visual type or which role a field belongs in: those are the mapper's decisions,
and copying its rules here would only reproduce its blind spots. How close this gets to a
hand-written oracle is measured against ``samples/Book1/expected.toml`` in the tests.
"""

from __future__ import annotations

from t2pbi.fidelity.expectations import FieldSpec, SheetExpectation, WorkbookExpectations
from t2pbi.ir.tableau_ir import (
    TableauCalculatedField,
    TableauFieldRef,
    TableauRole,
    TableauWorkbook,
    TableauWorksheet,
    counted_table,
    strip_brackets,
)

# Tableau column-instance prefixes -> field-spec qualifiers.
_DATE_LEVELS = {"yr": "year", "tyr": "year", "qr": "quarter", "tqr": "quarter",
                "mn": "month", "tmn": "month", "dy": "day", "tdy": "day",
                "wk": "week", "twk": "week", "wd": "weekday"}
_AGGREGATIONS = {"sum": "sum", "avg": "avg", "cnt": "count", "cntd": "countd",
                 "min": "min", "max": "max", "median": "median"}
_ENCODINGS = ("color", "size", "text", "label", "tooltip")


def derive_expectations(workbook: TableauWorkbook, workbook_file: str) -> WorkbookExpectations:
    calcs = {
        strip_brackets(calc.name): calc for ds in workbook.datasources for calc in ds.calculated_fields
    }
    names = workbook.display_names()
    parameters = frozenset(strip_brackets(p.name) for p in workbook.parameters)
    tooltip_sheets = {name for ws in workbook.worksheets for name in ws.tooltip_sheets}
    sheets = []
    for ws in workbook.worksheets:
        sheet = _worksheet(ws, calcs, names, ws.name in tooltip_sheets, parameters)
        # A sheet on a dashboard is seen there (the first one showing it), hidden or not: authors
        # often leave a dashboard's sheets unhidden (account_management: all 44). A tooltip sheet
        # keeps its page, as the tooltip.
        shown_on = [d.name for d in workbook.dashboards if ws.name in d.worksheet_names]
        if shown_on and sheet.kind != "tooltip":
            sheet.page = shown_on[0]
        if sheet.kind == "tooltip":
            sheet.tooltip_hosts = [w.name for w in workbook.worksheets if ws.name in w.tooltip_sheets]
        sheets.append(sheet)
    for dashboard in workbook.dashboards:
        contains = list(dict.fromkeys(z.worksheet for z in dashboard.zones if z.kind == "worksheet" and z.worksheet))
        slicers = []
        for zone in dashboard.zones:
            spec = field_spec(zone.field, calcs, names, parameters) if zone.kind == "filter" and zone.field else None
            if spec is not None and spec.qualifier is None and spec not in slicers:
                slicers.append(spec)  # filter cards on measures aren't slicers
        sheets.append(SheetExpectation(name=dashboard.name, kind="dashboard", contains=contains, slicers=slicers))
    return WorkbookExpectations(workbook=workbook_file, sheets=sheets)


def _worksheet(
    ws: TableauWorksheet,
    calcs: dict[str, TableauCalculatedField],
    names: dict[str, str],
    is_tooltip: bool,
    parameters: frozenset[str] = frozenset(),
) -> SheetExpectation:
    refs = [*ws.rows, *ws.cols, *ws.measure_names]
    kinds = (*_ENCODINGS, "lod") if ws.is_map else _ENCODINGS
    refs += [e.field for e in ws.encodings if e.kind in kinds]
    fields: list[FieldSpec] = []
    for ref in refs:
        spec = field_spec(ref, calcs, names, parameters)
        if spec is not None and spec not in fields:
            fields.append(spec)

    sort = None
    for s in ws.sorts:
        by = s.by if s.by is not None else s.dimension
        by = field_spec(by, calcs, names, parameters)
        if by is not None:
            sort = (by, "ascending" if s.direction == "asc" else "descending")
            break

    return SheetExpectation(
        name=ws.name,
        kind="tooltip" if is_tooltip else "worksheet",
        title=ws.title or ws.name,
        title_fields=list(ws.title_fields) if ws.title else [],
        fields=fields,
        sort=sort,
    )


def field_spec(
    ref: TableauFieldRef,
    calcs: dict[str, TableauCalculatedField],
    names: dict[str, str] | None = None,
    parameters: frozenset[str] = frozenset(),
) -> FieldSpec | None:
    """The field spec a Tableau column instance should become in Power BI. ``names`` maps a
    column's internal name to the name Tableau shows (``TableauWorkbook.display_names``): the
    migrated model is named after what users see. ``parameters``: the workbook's parameters'
    internal names; a parameter on a shelf shows its value, a measure in the model."""

    agg = ref.aggregation
    name = (names or {}).get(ref.field, ref.field)
    table = counted_table(ref)
    if table is not None:
        return FieldSpec(table, "rowcount")
    if ref.field in parameters and agg == "none":
        return FieldSpec(name, "measure")
    calc = calcs.get(ref.field)
    if calc is not None and calc.row_level:
        name = calc.display_name  # a calculated column: placed like any column, below
    elif calc is not None:
        if agg == "usr" or calc.role is TableauRole.MEASURE:
            return FieldSpec(calc.display_name, "measure")
        return FieldSpec(calc.display_name)  # a dimension calc: a column, e.g. a colour split
    if agg in _DATE_LEVELS:
        return FieldSpec(name, _DATE_LEVELS[agg])
    if agg in _AGGREGATIONS:
        return FieldSpec(name, _AGGREGATIONS[agg])
    return FieldSpec(name)
