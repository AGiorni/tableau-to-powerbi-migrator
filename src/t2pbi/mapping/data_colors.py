"""Tableau's palette colours -> the colours a Power BI chart draws its data in.

A Tableau sheet coloured by a discrete field keeps a palette map, value -> colour, assigned by the
author (call_center: Above SLA green, Within SLA light green, Below SLA grey). Two cases:

- the field is drawn by the chart (its series, or a pie's slices): each value gets its colour,
  selected by the value itself (``PBIDataColor``);
- the field is a calculation the chart doesn't draw, colouring the marks: the dashboards'
  "highlight the top bar" (call_center Top Reason: true -> green, false -> grey). A Power BI bar
  chart colours its bars by a measure returning the colour (conditional formatting by field value):
  a hidden "<field> (colour)" measure maps the calculation's value to Tableau's colour;
- coloured by Measure Names, each measure is a series of its own, in its own colour.

Tableau writes each value as its own literal: ``"East"`` (a string), ``true``/``false``, ``3``;
``%null%`` and dates aren't mapped.
"""

from __future__ import annotations

import re

from t2pbi.ir.powerbi_ir import (
    FieldKind,
    PBIDataColor,
    PBIDataType,
    PBIFieldRef,
    PBIMeasure,
    PBIModel,
    PBIVisual,
)
from t2pbi.ir.tableau_ir import TableauEncoding, TableauWorkbook, TableauWorksheet

_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")

# The charts that colour their series or categories one by one (dataPoint.fill), and those that
# also colour each bar by a measure: Power BI offers no field-value colour on lines or slices.
_COLOURED_TYPES = {
    "clusteredBarChart", "clusteredColumnChart", "barChart", "columnChart",  # barChart: stacked
    "hundredPercentStackedBarChart", "hundredPercentStackedColumnChart", "lineChart", "areaChart",
    "stackedAreaChart", "hundredPercentStackedAreaChart", "pieChart", "donutChart", "treemap",
    "funnel", "scatterChart", "lineClusteredColumnComboChart", "lineStackedColumnComboChart",
}
_BAR_TYPES = {"clusteredBarChart", "clusteredColumnChart", "barChart", "columnChart"}
# The wells whose values a dataPoint selector can match.
_SERIES_ROLES = ("Series", "Legend", "Category", "Group")
# The wells whose measures a chart draws as series of their own.
_MEASURE_ROLES = ("Y", "Y2", "Values", "X")


def colour_name(field: str) -> str:
    return f"{field} (colour)"


def colour_encoding(ws: TableauWorksheet) -> TableauEncoding | None:
    """The sheet's colour encoding when Tableau's palette assigns its colours."""

    return next((e for e in ws.encodings if e.kind == "color" and e.palette), None)


def add_colour_measures(workbook: TableauWorkbook, model: PBIModel) -> None:
    """For each sheet coloured by a calculation (a measure), a hidden measure returning Tableau's
    colour for its value, in that measure's table. One per measure: Tableau keeps a field's palette
    on its datasource, so every sheet colouring by it colours alike."""

    from t2pbi.mapping.visual_mapper import _lookups, _resolve_field

    column_table, measure_table, display_names = _lookups(workbook, model)
    tables = {t.name: t for t in model.tables}
    taken = {m.name.casefold() for t in model.tables for m in t.measures} | {
        c.name.casefold() for t in model.tables for c in t.columns}
    for ws in workbook.worksheets:
        enc = colour_encoding(ws)
        if enc is None:
            continue
        field = _resolve_field(enc.field, column_table, measure_table, display_names)
        if field is None or field.kind is not FieldKind.MEASURE or colour_name(field.property).casefold() in taken:
            continue
        dax = _colour_dax(f"[{field.property.replace(']', ']]')}]", enc.palette)
        if dax is None:
            continue
        tables[field.entity].measures.append(PBIMeasure(
            name=colour_name(field.property), expression=dax, is_hidden=True,
            description="Tableau's palette colour for each value of the measure (colours the data points).",
        ))
        taken.add(colour_name(field.property).casefold())


def _colour_dax(value: str, palette: dict[str, str]) -> str | None:
    """DAX returning ``palette``'s colour for ``value``: an IF for a true/false palette (a number
    reads as true when not 0), else a SWITCH over the values. Any error (a value of another type)
    gives no colour, so the chart keeps its default instead of failing."""

    colours = {k: v for k, v in palette.items() if _HEX.fullmatch(v)}
    if colours and set(colours) <= {"true", "false"}:
        true, false = (f'"{colours[k]}"' if k in colours else "BLANK()" for k in ("true", "false"))
        body = f"IF(v, {true}, {false})"
    else:
        cases = [(lit, colour) for k, colour in colours.items() if (lit := _dax_literal(k)) is not None]
        if not cases:
            return None
        body = "SWITCH(v, " + ", ".join(f'{lit}, "{colour}"' for lit, colour in cases) + ")"
    return f"VAR v = {value}\nRETURN IFERROR({body}, BLANK())"


def _dax_literal(value: str) -> str | None:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return '"' + value[1:-1].replace('""', '"').replace('"', '""') + '"'
    if _NUMBER.fullmatch(value):
        return value
    return None


def visual_colours(
    ws: TableauWorksheet,
    visual: PBIVisual,
    resolve,
    measure_table: dict[str, str],
    column_types: dict[tuple[str, str], PBIDataType],
) -> tuple[list[PBIDataColor], PBIFieldRef | None]:
    """The visual's colours from the sheet's palette: (per-value colours, colour measure)."""

    if visual.visual_type not in _COLOURED_TYPES:
        return [], None
    by_field = _field_colours(ws, visual, resolve, measure_table, column_types)
    if by_field[0] or by_field[1]:
        return by_field
    # Coloured by Measure Names: each measure drawn as its own series, in its own colour. On a dual
    # axis the other pane may colour by a field (call_center: sentiment bars by Top Sentiment, their
    # reference marks by Measure Names): the field's colours, drawn on the bars, come first.
    drawn = [f for role in _MEASURE_ROLES for f in visual.wells.get(role, [])]
    return _dedup_fields([
        PBIDataColor(field=field, color=colour) for ref, colour in ws.measure_colors
        if _HEX.fullmatch(colour) and (field := resolve(ref)) is not None and field in drawn
    ]), None


def _field_colours(ws, visual, resolve, measure_table, column_types) -> tuple[list[PBIDataColor], PBIFieldRef | None]:
    from t2pbi.mapping.visual_mapper import _filter_literal

    enc = colour_encoding(ws)
    field = resolve(enc.field) if enc is not None else None
    if enc is None or field is None:
        return [], None
    if field.kind is FieldKind.COLUMN:
        if not any(field in visual.wells.get(role, []) for role in _SERIES_ROLES):
            return [], None
        data_type = column_types.get((field.entity, field.property), PBIDataType.STRING)
        return [
            PBIDataColor(field=field, value=literal, color=colour)
            for value, colour in enc.palette.items()
            if _HEX.fullmatch(colour) and (literal := _filter_literal(value, data_type)) not in (None, "null")
        ], None
    name = colour_name(field.property)
    series = any(visual.wells.get(role) for role in ("Series", "Legend"))
    if visual.visual_type in _BAR_TYPES and not series and name in measure_table:
        return [], PBIFieldRef(entity=measure_table[name], property=name, kind=FieldKind.MEASURE)
    return [], None


def _dedup_fields(colours: list[PBIDataColor]) -> list[PBIDataColor]:
    """One colour per field: two Tableau instances of one measure resolve to the same series."""

    seen: list[PBIFieldRef] = []
    kept = []
    for colour in colours:
        if colour.field not in seen:
            seen.append(colour.field)
            kept.append(colour)
    return kept
