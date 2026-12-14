"""What a Tableau sheet or dashboard shows, read from the IR: the facts the refinement agent and
the visual judge are given about the original, as field specs ("Sales:sum", "Order Date:month").

Also the ids of a dashboard's elements (``sheet '<name>'``, ``filter '<field>'``,
``text '<first words>'``): the judge keys its findings by them, so they come from the workbook,
which never changes, and a problem keeps its key from round to round.
"""

from __future__ import annotations

from typing import Any

from t2pbi.fidelity.derived import field_spec
from t2pbi.ir.tableau_ir import (
    TableauDashboard,
    TableauDashboardZone,
    TableauWorkbook,
    TableauWorksheet,
    strip_brackets,
)

# Members listed per filter, and colours per palette, before the rest is counted.
_LIST_LIMIT = 12
# Words of a text object kept in its id.
_TEXT_ID_WORDS = 6


def tableau_facts(workbook: TableauWorkbook, sheet: str) -> dict[str, Any]:
    """What the Tableau sheet (or dashboard) named ``sheet`` shows."""

    spec = _specs(workbook)
    for ws in workbook.worksheets:
        if ws.name == sheet:
            return _worksheet_facts(workbook, ws, spec)
    for dash in workbook.dashboards:
        if dash.name == sheet:
            return _dashboard_facts(workbook, dash, spec)
    return {"sheet": sheet, "note": "not found in the Tableau workbook"}


def zone_ids(workbook: TableauWorkbook, dash: TableauDashboard) -> list[tuple[str, TableauDashboardZone]]:
    """A dashboard's zones shown when it opens, with their element ids, in the dashboard's order,
    each element once: ``sheet '<name>'``, ``filter '<field>'`` or ``text '<first words>'``. A zone
    the author hid, a sheet a toggle swapped out (collapsed) or one parked outside the dashboard
    isn't one: Tableau doesn't show it, and its visual is hidden too (DEVLOG 2026-12-09)."""

    spec = _specs(workbook)
    seen: set[str] = set()
    found = []
    for zone in dash.zones:
        if not zone.shown:
            continue
        if zone.kind == "worksheet" and zone.worksheet:
            element = f"sheet '{zone.worksheet}'"
        elif zone.kind == "filter" and zone.field is not None:
            element = f"filter '{spec(zone.field).split(':', 1)[0]}'"
        elif zone.kind == "text" and zone_text(zone):
            element = f"text '{' '.join(zone_text(zone).split()[:_TEXT_ID_WORDS])}'"
        else:
            continue
        if element not in seen:
            seen.add(element)
            found.append((element, zone))
    return found


def zone_text(zone: TableauDashboardZone) -> str:
    """A text zone's text, its lines joined by newlines."""

    return "\n".join("".join(run.text for run in line) for line in zone.paragraphs).strip()


def _specs(workbook: TableauWorkbook):
    calcs = {strip_brackets(c.name): c for ds in workbook.datasources for c in ds.calculated_fields}
    names = workbook.display_names()
    return lambda ref: str(field_spec(ref, calcs, names))


def _worksheet_facts(workbook: TableauWorkbook, ws: TableauWorksheet, spec) -> dict[str, Any]:
    by_raw = {r.raw: spec(r) for r in (*ws.rows, *ws.cols) if r.raw}
    encodings: dict[str, Any] = {}
    for e in ws.encodings:
        encodings.setdefault(e.kind, []).append(spec(e.field))
    facts: dict[str, Any] = {
        "sheet": ws.name,
        "mark": ws.mark_class,
        "columns_shelf": [spec(r) for r in ws.cols],
        "rows_shelf": [spec(r) for r in ws.rows],
        # One field per kind as a string; several (tooltip, detail) as a list.
        "encodings": {kind: fields[0] if len(fields) == 1 else fields for kind, fields in encodings.items()},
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
    colours = {spec(e.field): _capped(e.palette) for e in ws.encodings if e.kind == "color" and e.palette}
    if colours:
        facts["colours"] = colours
    if ws.measure_colors:
        facts["measure_colours"] = {spec(ref): colour for ref, colour in ws.measure_colors}
    if ws.label:
        facts["mark_label"] = ["".join(part if isinstance(part, str) else f"<{spec(part)}>" for part in line)
                               for line in ws.label]
    if ws.filters:
        facts["filters"] = [_filter(f, spec) for f in ws.filters]
    if ws.dual_axes:
        facts["dual_axes"] = {shelf: [by_raw.get(raw, raw) for raw in raws] for shelf, raws in ws.dual_axes.items()}
    if ws.axis_marks:
        facts["mark_per_axis"] = {by_raw.get(raw, raw): mark for raw, mark in ws.axis_marks.items()}
    return facts


def _dashboard_facts(workbook: TableauWorkbook, dash: TableauDashboard, spec) -> dict[str, Any]:
    shown = [z.worksheet for z in dash.zones if z.kind == "worksheet" and z.shown]
    # On the dashboard but not shown when it opens: swapped out by a toggle, hidden by the author,
    # or parked outside it (a tooltip's sheet). Their visuals are hidden too.
    not_shown = [z.worksheet for z in dash.zones if z.kind == "worksheet" and not z.shown and z.worksheet not in shown]
    hidden = [ws.name for ws in workbook.worksheets if ws.hidden and ws.name in shown]
    visible = list(dict.fromkeys(name for name in shown if name and name not in hidden))
    facts: dict[str, Any] = {
        "dashboard": dash.name,
        "shows_sheets": shown,
        "filter_cards": [spec(z.field) for z in dash.zones if z.kind == "filter" and z.field and z.shown],
    }
    if not_shown:
        facts["sheets_on_it_not_shown_when_it_opens"] = list(dict.fromkeys(not_shown))
    if dash.width and dash.height:
        facts["size"] = [dash.width, dash.height]
    if dash.legend_sheets:
        facts["shows_the_colour_legend_of"] = dash.legend_sheets
    texts = [zone_text(z) for z in dash.zones if z.kind == "text" and z.shown and zone_text(z)]
    if texts:
        facts["text_objects"] = texts
    # Where each element sits, in % of the dashboard (Tableau's 100000-unit grid).
    facts["layout"] = [
        {"element": element, "x": round(z.x / 1000), "y": round(z.y / 1000), "w": round(z.w / 1000), "h": round(z.h / 1000)}
        for element, z in zone_ids(workbook, dash)
    ]
    sheets = {ws.name: ws for ws in workbook.worksheets}
    if visible:
        facts["sheets_shown_here"] = {name: _worksheet_facts(workbook, sheets[name], spec)
                                      for name in visible if name in sheets}
    if hidden:
        # Hidden in Tableau: they have no page of their own, so this page is the only
        # place their visuals are fixed.
        facts["hidden_sheets_shown_here"] = {name: _worksheet_facts(workbook, sheets[name], spec) for name in hidden}
    return facts


def _filter(f, spec) -> dict[str, Any]:
    found: dict[str, Any] = {"field": spec(f.field), "kind": f.kind}
    if f.members:
        members = ["Null" if m is None else m for m in f.members]
        found["members"] = members[:_LIST_LIMIT] + ([f"... {len(members) - _LIST_LIMIT} more"]
                                                    if len(members) > _LIST_LIMIT else [])
    for key in ("count", "by", "low", "high"):
        value = getattr(f, key)
        if value is not None:
            found[key] = value
    return found


def _capped(palette: dict[str, str]) -> dict[str, str]:
    items = list(palette.items())
    capped = dict(items[:_LIST_LIMIT])
    if len(items) > _LIST_LIMIT:
        capped["..."] = f"{len(items) - _LIST_LIMIT} more"
    return capped
