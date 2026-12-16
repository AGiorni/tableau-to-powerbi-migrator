"""Map Tableau worksheets to Power BI report pages and visuals.

Each worksheet becomes one visual. Field references from the worksheet's shelves and colour
encoding are resolved against the migrated model (columns vs measures) and placed into the
appropriate field wells for the chosen visual type.

Pages follow what a Tableau viewer can open as a tab (:func:`_gets_own_page`): every dashboard is
a page holding its worksheets' visuals, and a worksheet gets a page of its own unless it's hidden
in Tableau and shown on a dashboard. A worksheet shown in another sheet's tooltip ("viz in
tooltip") becomes a hidden report-page tooltip, linked from every copy of its host's visual.

What each visual shows is read from the worksheet, never assumed: its custom title (the static
part), the fields on its Tooltip shelf, its sort (else the dimension's own order, Tableau's
default), Tableau's default stacking (areas, and bars split by a colour dimension), and row
counts of a logical table, bound to the ``COUNTROWS`` measure the model mapper adds.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from t2pbi.ir.powerbi_ir import (
    FieldKind,
    PBIDataType,
    PBIFieldRef,
    PBIFilter,
    PBIModel,
    PBIParagraph,
    PBIReportPage,
    PBITextRun,
    PBIVisual,
    new_object_name,
)
from t2pbi.ir.tableau_ir import (
    DASHBOARD_GRID,
    TableauDashboardZone,
    TableauDataType,
    TableauFieldRef,
    TableauFilter,
    TableauRole,
    TableauTextRun,
    TableauWorkbook,
    TableauWorksheet,
    counted_table,
    strip_brackets,
)
from t2pbi.llm.events import report_unusable
from t2pbi.mapping import data_colors, date_levels, kpi_labels, quick_calcs
from t2pbi.mapping.model_mapper import UNTRANSLATED_DAX, row_count_measure_name
from t2pbi.mapping.report import IssueSeverity, MigrationReport
from t2pbi.mapping.visual_catalog import VISUAL_CATALOG, enforce_wells
from t2pbi.mapping.visual_decision import (
    Ambiguity,
    DefaultRouter,
    MappingDecision,
    VisualRouter,
)

# Tableau aggregation code -> Power BI QueryAggregateFunction enum.
# 0=Sum,1=Average,2=DistinctCount,3=Min,4=Max,5=Count,6=Median (per official PBIR docs).
_AGG_FUNCTION = {"sum": 0, "avg": 1, "cntd": 2, "min": 3, "max": 4, "cnt": 5, "count": 5, "median": 6}

# Tableau mark class -> Power BI visual type, by chart orientation. Tableau stacks area marks by
# default ("Stack Marks: Automatic"), so an area chart is a stacked one; bars stack too when a
# colour dimension splits them (_STACKED_TYPE). Line marks never stack.
# Not read yet: an explicit "Stack Marks: Off" (BACKLOG; its XML form isn't confirmed).
_VERTICAL_TYPE = {"Bar": "clusteredColumnChart", "Line": "lineChart", "Area": "stackedAreaChart"}
_HORIZONTAL_TYPE = {"Bar": "clusteredBarChart", "Line": "lineChart", "Area": "stackedAreaChart"}
_STACKED_TYPE = {"clusteredColumnChart": "columnChart", "clusteredBarChart": "barChart"}

# Charts whose legend is what names their parts (no axis labels them).
_SLICED_TYPES = {"pieChart", "donutChart"}

# Visual types whose "Category" is a location, not an ordered axis: no default sort.
_UNORDERED_TYPES = {"azureMap", "map", "filledMap"}

# Power BI Desktop's default size for a report-page tooltip.
_TOOLTIP_PAGE_SIZE = (320, 240)
_TABLE_MARKS = {"Text", "Square"}
# Marks Tableau draws a scatter plot with when measures sit on both Rows and Columns.
_SCATTER_MARKS = {"Automatic", "Circle", "Shape"}
# Encodings whose measures a card shows (the big numbers of a KPI sheet).
_CARD_ENCODINGS = {"text", "label"}

# Marks with a deterministic chart rule; other marks are routed to the router as unmatched.
_RECOGNIZED_MARKS = set(_VERTICAL_TYPE) | {"Automatic"}

# Visual types the router may choose from for a worksheet no deterministic rule could map.
_FALLBACK_CANDIDATES = (
    "clusteredColumnChart", "clusteredBarChart", "lineChart", "areaChart",
    "pieChart", "donutChart", "scatterChart", "tableEx", "pivotTable",
    "cardVisual", "gauge", "treemap", "funnel", "waterfallChart", "ribbonChart", "azureMap",
)

# Page canvas is 1920x1080; place one visual with a margin.
_VISUAL_BOX = {"x": 40.0, "y": 40.0, "width": 1840.0, "height": 1000.0}


def map_visuals(
    workbook: TableauWorkbook,
    model: PBIModel,
    report: MigrationReport,
    router: VisualRouter | None = None,
) -> list[PBIReportPage]:
    """Build one visual per worksheet, a page for each worksheet a Tableau viewer can open, and a
    page per dashboard. Worksheets with no mappable fields are skipped.

    Deterministic rules decide each worksheet's mapping; ambiguous ones are handed to ``router``
    (default: keep the rule-based guess and flag it). Every mapping is then checked against the
    visual catalog so only roles the visual supports are emitted.
    """

    router = router or DefaultRouter()
    column_table, measure_table, display_names = _lookups(workbook, model)
    column_types = {(t.name, c.name): c.data_type for t in model.tables for c in t.columns}
    # Calculation formulas by internal name: a few chart recipes are recognised by them.
    formulas = {strip_brackets(c.name): c.formula for ds in workbook.datasources for c in ds.calculated_fields}
    date_fields = frozenset(strip_brackets(f.name) for ds in workbook.datasources
                            for f in [*ds.columns, *ds.calculated_fields]
                            if f.datatype in (TableauDataType.DATE, TableauDataType.DATETIME))
    untranslated = {(t.name, f.name) for t in model.tables for f in [*t.measures, *t.columns]
                    if (f.expression or "").strip() == UNTRANSLATED_DAX}
    tooltip_sheets = {name for ws in workbook.worksheets for name in ws.tooltip_sheets}
    dashboards_of: dict[str, list[str]] = {}
    for dash in workbook.dashboards:
        for name in dash.worksheet_names:
            dashboards_of.setdefault(name, []).append(dash.name)

    pages: list[PBIReportPage] = []
    by_worksheet: dict[str, PBIVisual] = {}
    for ws in workbook.worksheets:
        decision = _map_worksheet(ws, column_table, measure_table, display_names, formulas, date_fields)
        if decision is None:
            report.add(
                IssueSeverity.WARNING,
                "visual",
                ws.name,
                "Worksheet had no mappable fields (e.g. a map or Measure Names sheet); skipped.",
            )
            continue

        if decision.ambiguity is not None:
            reasons = "; ".join(decision.ambiguity.reasons)
            decision = router.resolve(decision)
            if decision.llm_unused:  # the LLM was asked, and its choice couldn't be used: never silently
                report.add(IssueSeverity.WARNING, "visual", ws.name,
                           f"The LLM's choice of visual wasn't used ({decision.llm_unused}); the rules' choice is kept.")
                report_unusable(f"visual router: {ws.name}", decision.llm_unused)
            if not decision.visual_type or not decision.wells:
                report.add(
                    IssueSeverity.WARNING,
                    "visual",
                    ws.name,
                    f"No visual could be determined ({reasons}); skipped. "
                    "Enable an LLM router to migrate unmatched worksheets.",
                )
                continue
            report.add(
                IssueSeverity.INFO,
                "visual",
                ws.name,
                f"Mapping ({reasons}) resolved by {decision.source.value} to "
                f"'{decision.visual_type}'. Review recommended.",
            )

        wells, warnings = enforce_wells(decision.visual_type, decision.wells)
        missing = _missing_required(decision.visual_type, wells)
        if missing:
            # Never write a visual Power BI rejects: a chart without its axis falls back to what
            # can show the fields that did migrate.
            fallback = _without_required_roles(wells)
            report.add(
                IssueSeverity.WARNING, "visual", ws.name,
                f"'{decision.visual_type}' needs {', '.join(missing)}, which couldn't be migrated; "
                f"shown as '{fallback.visual_type}' instead.",
            )
            decision = decision.model_copy(update={"visual_type": fallback.visual_type})
            wells, warnings = enforce_wells(fallback.visual_type, fallback.wells)
        for warning in warnings:
            report.add(IssueSeverity.WARNING, "visual", ws.name, warning)
        if not wells:
            report.add(
                IssueSeverity.WARNING,
                "visual",
                ws.name,
                "No valid field wells after catalog validation; skipped.",
            )
            continue

        sort_field, descending = _sort_of(ws, wells, decision, column_table, measure_table, display_names)
        visual = _to_visual(decision, wells, ws.title or ws.name, sort_field, descending)
        visual.source_sheet = ws.name
        visual.filters = _map_filters(ws, column_table, measure_table, display_names, column_types, report, formulas,
                                      untranslated)
        visual.data_colors, visual.color_measure = data_colors.visual_colours(
            ws, visual, lambda ref: _resolve_field(ref, column_table, measure_table, display_names),
            measure_table, column_types,
        )
        by_worksheet[ws.name] = visual
        if _gets_own_page(ws, ws.name in tooltip_sheets, dashboards_of.get(ws.name, []), report):
            if ws.name in tooltip_sheets:
                pages.append(_tooltip_page(ws.name, visual))
            else:
                pages.append(PBIReportPage(name=new_object_name(), display_name=ws.name, visuals=[visual]))

    _link_tooltip_pages(workbook, by_worksheet, pages, report)  # before dashboards copy the hosts
    pages.extend(
        _map_dashboards(workbook, by_worksheet, column_table, measure_table, display_names, report)
    )
    return pages


def _gets_own_page(ws: TableauWorksheet, in_a_tooltip: bool, shown_on: list[str], report: MigrationReport) -> bool:
    """Whether a worksheet becomes a page of its own.

    - shown in another sheet's tooltip: yes, hidden or not (it becomes the tooltip page);
    - shown on a dashboard: no, hidden or not — it's a visual on that dashboard's page. A sheet
      built for a dashboard is a part of it, and authors often leave such sheets unhidden
      (account_management: all 44 sheets of its one dashboard visible, 45 pages); a page of its
      own repeats the dashboard's visual (owner's decision, 2026-12-02);
    - on no dashboard and visible: yes, a view of its own;
    - hidden and on no dashboard (only in a story, which isn't migrated): yes, with a warning,
      so nothing is lost.
    """

    if in_a_tooltip:
        return True
    if shown_on:
        report.add(
            IssueSeverity.INFO, "visual", ws.name,
            f"{'Hidden in Tableau' if ws.hidden else 'Part of a dashboard'}: no page of its own; it's a visual on "
            + ", ".join(f"'{d}'" for d in shown_on) + ".",
        )
        return False
    if not ws.hidden:
        return True
    report.add(
        IssueSeverity.WARNING, "visual", ws.name,
        "Hidden in Tableau but shown on no dashboard (stories aren't migrated); "
        "kept as a page of its own so nothing is lost.",
    )
    return True


def _to_visual(
    decision: MappingDecision,
    wells: dict[str, list[PBIFieldRef]],
    title: str,
    sort_field: PBIFieldRef | None,
    sort_descending: bool,
) -> PBIVisual:
    return PBIVisual(
        name=new_object_name(),
        visual_type=decision.visual_type,
        title=title,
        wells=wells,
        sort_field=sort_field,
        sort_descending=sort_descending,
        data_bars=decision.data_bars and decision.visual_type in ("tableEx", "pivotTable"),
        card_label=decision.card_label if decision.visual_type == "cardVisual" else None,
        card_reference=decision.card_reference if decision.visual_type == "cardVisual" else None,
        **_VISUAL_BOX,
    )


def _lookups(workbook: TableauWorkbook, model: PBIModel) -> tuple[dict, dict[str, str], dict]:
    """The maps a shelf field resolves through: column -> table, measure -> table, internal
    name -> the name Tableau shows."""

    column_table: dict = {c.name: t.name for t in model.tables for c in t.columns}
    measure_table = {m.name: t.name for t in model.tables for m in t.measures}
    # Shelves reference fields by internal name; the model's columns and measures carry the names
    # Tableau shows (captions). Resolve every reference through this map.
    display_names: dict = workbook.display_names()
    # Two datasources may each have a field of one internal name, shown differently ("Number of
    # Records" / "Number of Records (Quota)"), and two tables a column of one name (call_center:
    # "Call Center"): a shelf field resolves in its own datasource first, keyed (datasource, name).
    for ds in workbook.datasources:
        for f in [*ds.columns, *ds.calculated_fields, *ds.sets]:
            display_names[(ds.name, strip_brackets(f.name))] = f.display_name
    column_table.update(
        {(t.source_datasource, c.name): t.name for t in model.tables if t.source_datasource for c in t.columns}
    )
    return column_table, measure_table, display_names


def field_resolver(workbook: TableauWorkbook, model: PBIModel) -> Callable[[TableauFieldRef], PBIFieldRef | None]:
    """Resolve a shelf field to the model column, aggregation or measure a visual binds."""

    column_table, measure_table, display_names = _lookups(workbook, model)
    return lambda ref: _resolve_field(ref, column_table, measure_table, display_names)


def _sort_of(
    ws: TableauWorksheet,
    wells: dict[str, list[PBIFieldRef]],
    decision: MappingDecision,
    column_table: dict[str, str],
    measure_table: dict[str, str],
    display_names: dict[str, str],
) -> tuple[PBIFieldRef | None, bool]:
    """The visual's sort: the worksheet's own sort when it names a field the visual shows; else
    Tableau's default, the outermost header in its own order: a discrete measure leading the
    headers (a rank: #1, #2, ...) orders by its values, otherwise the axis dimension (alphabetical,
    or by date); else whatever the router decided."""

    shown = [f for fields in wells.values() for f in fields]

    def resolve(ref: TableauFieldRef) -> PBIFieldRef | None:
        return _resolve_field(ref, column_table, measure_table, display_names)

    # A percent of total orders its marks as its base does: a sort by SUM(x) follows x's % of
    # Total when that is what the visual shows (web_traffic's sessions-by-device donut).
    share_of: list[tuple[PBIFieldRef, PBIFieldRef]] = []
    for ref in [*ws.rows, *ws.cols, *(e.field for e in ws.encodings)]:
        if ref.table_calc == "pcto" and (calc := quick_calcs.quick_calc(ws, ref, resolve)) is not None:
            base = resolve(ref.model_copy(update={"table_calc": None}))
            if base is not None:
                share_of.append((base, PBIFieldRef(entity=calc.table, property=calc.name, kind=FieldKind.MEASURE)))
    spec = VISUAL_CATALOG.get(decision.visual_type)
    tooltips = spec.roles.get("Tooltips") if spec is not None else None
    for sort in ws.sorts:
        ref = sort.by if sort.by is not None else sort.dimension
        target = resolve(ref)
        if target is not None and target not in shown:
            target = next((share for base, share in share_of if base == target), target)
        if target is not None and target in shown:
            return target, sort.direction == "desc"
        # Tableau sorts a header by any measure; a Power BI visual sorts by a field of its query.
        # A chart carries the measure as a tooltip and sorts by it (web_traffic: each KPI's bars
        # by the selected KPI's value, a measure the bars don't show), when the sorted header is
        # its axis: a sort of a legend or small-multiples field would reorder a trend's months
        # instead. The wells are extended in place.
        axis = wells.get("Category", [])[:1]
        if (target is not None and target.kind is not FieldKind.COLUMN and sort.by is not None
                and tooltips in ("Measure", "GroupingOrMeasure") and axis and resolve(sort.dimension) == axis[0]):
            wells.setdefault("Tooltips", []).append(target)
            return target, sort.direction == "desc"
    for shelf in (ws.rows, ws.cols):
        if shelf and shelf[0].role is TableauRole.DIMENSION:
            lead = _resolve_field(shelf[0], column_table, measure_table, display_names)
            if lead is not None and lead.kind is not FieldKind.COLUMN and lead in shown:
                return lead, False
    axis = wells.get("Category")
    if axis and decision.visual_type not in _UNORDERED_TYPES:
        return axis[0], False
    return decision.sort_field, decision.sort_descending


def _tooltip_page(sheet: str, visual: PBIVisual) -> PBIReportPage:
    """A viz-in-tooltip sheet as a hidden report-page tooltip, its visual filling the page."""

    width, height = _TOOLTIP_PAGE_SIZE
    fitted = visual.model_copy(update={
        "name": new_object_name(), "x": 0.0, "y": 0.0, "width": float(width), "height": float(height),
    })
    return PBIReportPage(
        name=new_object_name(), display_name=sheet, visuals=[fitted], tooltip=True, width=width, height=height,
    )


def _link_tooltip_pages(
    workbook: TableauWorkbook,
    by_worksheet: dict[str, PBIVisual],
    pages: list[PBIReportPage],
    report: MigrationReport,
) -> None:
    """Point each host visual at the tooltip page of the sheet in its tooltip. Its page shows the
    same visual object and dashboards copy it, so every copy of the host gets the hover."""

    tooltip_pages = {p.display_name: p.name for p in pages if p.tooltip}
    for ws in workbook.worksheets:
        host = by_worksheet.get(ws.name)
        tips = [t for t in ws.tooltip_sheets if t in tooltip_pages]
        if host is None or not tips:
            continue
        host.tooltip_page = tooltip_pages[tips[0]]
        if len(tips) > 1:
            report.add(
                IssueSeverity.WARNING, "visual", ws.name,
                f"Its tooltip shows several sheets ({', '.join(tips)}); Power BI shows one report-page "
                f"tooltip per visual, so only '{tips[0]}' is linked.",
            )


# A dashboard's page gets the dashboard's size (a fixed size, or a range's largest), so positions
# and text keep Tableau's proportions; a dashboard of automatic size gets the default canvas
# (DEVLOG 2026-12-09, a layout stage).
_CANVAS_W = 1920
_CANVAS_H = 1080
# Each zone's place in the stacking order: Tableau draws a later zone over an earlier one.
_Z_STEP = 1000


def _map_dashboards(
    workbook: TableauWorkbook,
    by_worksheet: dict[str, PBIVisual],
    column_table: dict[str, str],
    measure_table: dict[str, str],
    display_names: dict[str, str],
    report: MigrationReport,
) -> list[PBIReportPage]:
    """Build one report page per dashboard: worksheet visuals placed by zone, plus filter slicers."""

    pages: list[PBIReportPage] = []
    for dash in workbook.dashboards:
        visuals: list[PBIVisual] = []
        seen_fields: set[tuple[str, str]] = set()
        width, height = (dash.width, dash.height) if dash.width and dash.height else (_CANVAS_W, _CANVAS_H)
        for order, zone in enumerate(dash.zones):
            box = _zone_box(zone, width, height) | {"z": order * _Z_STEP}
            # A zone Tableau parks outside the dashboard (a viz-in-tooltip sheet) isn't shown on it.
            hidden = zone.hidden or zone.off_dashboard
            if zone.kind == "text":
                # The dashboard's headings and labels (the sheets' own titles are mostly hidden).
                visuals.append(PBIVisual(
                    name=new_object_name(), visual_type="textbox", hidden=hidden,
                    paragraphs=[_paragraph(line) for line in zone.paragraphs],
                    background=zone.background, **box,
                ))
            elif zone.kind == "worksheet":
                source = by_worksheet.get(zone.worksheet or "")
                if source is None:
                    report.add(
                        IssueSeverity.INFO,
                        "dashboard",
                        dash.name,
                        f"Worksheet '{zone.worksheet}' has no migrated visual; omitted from dashboard.",
                    )
                    continue
                # Tableau shows a sheet's colour legend on a dashboard only as a zone of its own;
                # a pie's legend names its slices, so it stays.
                legend = zone.worksheet in dash.legend_sheets or source.visual_type in _SLICED_TYPES
                visuals.append(source.model_copy(update={
                    "name": new_object_name(), "hidden": not zone.shown,
                    "show_title": zone.show_title, "show_legend": legend, **box,
                }))
            elif zone.kind == "filter" and zone.field is not None:
                field = _resolve_field(zone.field, column_table, measure_table, display_names)
                if field is None or (field.entity, field.property) in seen_fields:
                    continue
                seen_fields.add((field.entity, field.property))
                if field.kind is not FieldKind.COLUMN:
                    report.add(
                        IssueSeverity.INFO,
                        "dashboard",
                        dash.name,
                        f"Filter on measure '{field.property}' not converted to a slicer "
                        "(slicers require a column).",
                    )
                    continue
                wells, _ = enforce_wells("slicer", {"Values": [field]})
                if wells:
                    visuals.append(
                        PBIVisual(
                            name=new_object_name(), visual_type="slicer", title=field.property,
                            wells=wells, hidden=hidden, **box,
                        )
                    )
        if visuals:
            pages.append(PBIReportPage(
                name=new_object_name(), display_name=dash.name, visuals=visuals, width=width, height=height,
            ))
    return pages


def _paragraph(line: list[TableauTextRun]) -> PBIParagraph:
    runs = [
        PBITextRun(
            value=run.text, bold=run.bold, italic=run.italic, underline=run.underline, color=run.color,
            size=run.size or None, font=run.font,
        )
        for run in line
    ]
    return PBIParagraph(runs=runs, align=next((run.align for run in line if run.align), None))


def _zone_box(zone: TableauDashboardZone, width: int, height: int) -> dict[str, float]:
    """A zone's place on the page: Tableau's grid scaled to the page. A worksheet zone that isn't
    shown (``zone.shown``: collapsed by a sheet swap, parked outside, hidden by the author) is a
    hidden visual; drawn, Desktop would move a 0-wide visual onto the page's top left."""

    return {
        "x": zone.x / DASHBOARD_GRID * width,
        "y": zone.y / DASHBOARD_GRID * height,
        "width": zone.w / DASHBOARD_GRID * width,
        "height": zone.h / DASHBOARD_GRID * height,
    }


def _map_worksheet(
    ws: TableauWorksheet,
    column_table: dict[str, str],
    measure_table: dict[str, str],
    display_names: dict[str, str],
    formulas: dict[str, str] | None = None,
    date_fields: frozenset[str] = frozenset(),
) -> MappingDecision | None:
    """``date_fields``: the internal names of the workbook's date and datetime fields."""

    def resolve(ref: TableauFieldRef) -> PBIFieldRef | None:
        return _resolve_field(ref, column_table, measure_table, display_names)

    def resolve_one(ref: TableauFieldRef) -> PBIFieldRef | None:
        # A quick table calculation (percent of total, running total) binds the measure the
        # model mapper wrote for it, not the plain aggregate.
        if ref.table_calc in quick_calcs.QUICK_CALCS:
            calc = quick_calcs.quick_calc(ws, ref, resolve)
            if calc is not None and measure_table.get(calc.name) == calc.table:
                return PBIFieldRef(entity=calc.table, property=calc.name, kind=FieldKind.MEASURE)
        return resolve(ref)

    def resolve_all(refs) -> list[PBIFieldRef]:
        return [f for r in refs if (f := resolve_one(r))]

    # A field twice on one shelf is a dual axis of itself (bars + labels, line + dots): one binding.
    row_dims, row_measures = _split(_dedup(resolve_all(ws.rows)))
    col_dims, col_measures = _split(_dedup(resolve_all(ws.cols)))
    # A track behind a dual axis's real bars has no place on Power BI's single axis: summed per
    # member it dwarfs them (call_center sentiment: an axis to 140M under counts of 1-4K).
    tracks = resolve_all(_tracks(ws, formulas or {}))
    row_measures = [m for m in row_measures if m not in tracks] or row_measures
    col_measures = [m for m in col_measures if m not in tracks] or col_measures
    color_dims, _ = _split(
        [f for e in ws.encodings if e.kind == "color" for f in resolve_all([e.field])]
    )
    measure_values = resolve_all(ws.measure_names)
    # Measure Values as an axis on Rows/Columns (not as text) draws its measures as marks:
    # - beside a real measure on that shelf, a dual axis that dots a sparkline's max and min
    #   (IF x = WINDOW_MAX(x)): a chart of that measure, the Measure Values measures as tooltips;
    # - alone, a chart of those measures (Sales and Profit as two lines).
    # A constant among them (MIN(0)) only anchors a lollipop's stem. Measure Values as text, or
    # off the shelves, is the Measure Names/Values table.
    plotted = resolve_all(r for r in ws.measure_names if not _placeholder(r, formulas or {}))
    values_axis = bool(ws.measure_values_on and plotted and ws.mark_class not in _TABLE_MARKS)
    riders: list[PBIFieldRef] = []
    if values_axis:
        # Beside Measure Values, a constant isn't a value and a discrete measure (a rank ordering
        # the rows) is a header, not an axis: only the rest are plotted.
        constants = resolve_all(r for r in [*ws.rows, *ws.cols] if _placeholder(r, formulas or {}))
        headers = [f for f in resolve_all(r for r in [*ws.rows, *ws.cols] if r.role is TableauRole.DIMENSION)
                   if f.kind is not FieldKind.COLUMN]
        row_measures = [m for m in row_measures if m not in constants and m not in headers]
        col_measures = [m for m in col_measures if m not in constants and m not in headers]
        beside = [*(row_measures if "rows" in ws.measure_values_on else []),
                  *(col_measures if "cols" in ws.measure_values_on else [])]
        if beside:
            riders = plotted
        elif "rows" in ws.measure_values_on:
            row_measures = _dedup([*row_measures, *plotted])
        else:
            col_measures = _dedup([*col_measures, *plotted])
        riders = _dedup([*riders, *headers])
    values_table = bool(ws.measure_names) and not values_axis
    encoding_fields = [f for e in ws.encodings for f in resolve_all([e.field])]
    # Tableau's Tooltip shelf -> the Tooltips role, which takes measures (and aggregations).
    _, tooltip_measures = _split([f for e in ws.encodings if e.kind == "tooltip" for f in resolve_all([e.field])])
    shelf_measures = _dedup(row_measures + col_measures)
    all_fields = _dedup([*row_dims, *col_dims, *shelf_measures, *encoding_fields, *measure_values])
    features = _worksheet_features(ws, row_dims, col_dims, row_measures, col_measures, color_dims)

    # A geographic worksheet -> map (location = dimensions, measure = size).
    if ws.is_map:
        # A spatial object (COLLECT(Geometry) of a shapefile) draws polygons; Power BI locates by
        # a place's name, so it isn't a location.
        spatial = [f for e in ws.encodings if e.field.aggregation == "clct" for f in resolve_all([e.field])]
        located = [f for f in all_fields if f not in spatial]
        return _map_geographic(located, tooltip_measures) or _fallback(all_fields, features)

    # Measures and no dimension anywhere: Tableau shows totals (a KPI sheet's big numbers) -> a card.
    card_measures = _dedup([*shelf_measures, *[f for e in ws.encodings if e.kind in _CARD_ENCODINGS
                                                 for f in resolve_all([e.field]) if f.kind is not FieldKind.COLUMN]])
    has_dimension = any(f.kind is FieldKind.COLUMN for f in [*row_dims, *col_dims, *encoding_fields])
    if card_measures and not has_dimension and not values_table:
        callout = kpi_labels.callout_name(ws.name)
        label = kpi_labels.split_label(ws)
        if callout in measure_table and label is not None:
            # Tableau's KPI text block: the card shows the label's lines as one callout and a
            # reference under it (see kpi_labels); the fields stay in the tooltips.
            reference = kpi_labels.reference_name(ws.name)
            return MappingDecision(
                visual_type="cardVisual",
                wells={"Data": [PBIFieldRef(entity=measure_table[callout], property=callout, kind=FieldKind.MEASURE)],
                       "Tooltips": _dedup([*card_measures, *tooltip_measures])},
                card_label=label.heading,
                card_reference=PBIFieldRef(entity=measure_table[reference], property=reference,
                                           kind=FieldKind.MEASURE) if reference in measure_table else None,
                rationale="KPI text block (a customized label of measures) -> card with a reference label.",
            )
        return MappingDecision(
            visual_type="cardVisual",
            wells={"Data": card_measures, "Tooltips": [f for f in tooltip_measures if f not in card_measures]},
            rationale="Measures with no dimension -> card.",
        )

    # A pie: the Angle encoding's measure split into slices by the Colour dimension.
    if ws.mark_class == "Pie":
        angle = [f for e in ws.encodings if e.kind == "wedge-size" for f in resolve_all([e.field])]
        if color_dims and angle:
            # Tableau's donut: the pie on a dual axis of two constants (MIN(0) twice), the second
            # pane a smaller blank circle over its centre. Power BI has the donut itself.
            axes = [r for r in [*ws.rows, *ws.cols] if r.role is TableauRole.MEASURE]
            donut = bool(ws.dual_axes) and len(axes) >= 2 and all(_placeholder(r, formulas or {}) for r in axes)
            return MappingDecision(
                visual_type="donutChart" if donut else "pieChart",
                wells={"Category": color_dims[:1], "Y": angle[:1],
                       "Tooltips": [f for f in tooltip_measures if f not in angle[:1]]},
                rationale="Pie mark: Colour -> slices (Category), Angle -> Y.",
            )

    # Nothing on Rows or Columns, a Size measure and dimensions on the marks: Tableau's treemap.
    size_measures = [f for e in ws.encodings if e.kind == "size" for f in resolve_all([e.field])
                     if f.kind is not FieldKind.COLUMN]
    mark_dims = _dedup([f for e in ws.encodings if e.kind in ("text", "label", "color", "lod")
                        for f in resolve_all([e.field]) if f.kind is FieldKind.COLUMN])
    if not (ws.rows or ws.cols) and size_measures and mark_dims and ws.mark_class in ("Automatic", "Square"):
        return MappingDecision(
            visual_type="treemap",
            wells={"Group": mark_dims[:1], "Details": mark_dims[1:2], "Values": size_measures[:1],
                   "Tooltips": [f for f in tooltip_measures if f not in size_measures[:1]]},
            rationale="Empty shelves, Size measure, dimensions on the marks -> treemap.",
        )

    # Tableau's waterfall recipe: Gantt bars along a dimension, sized by the negated step (-[X]).
    waterfall = _waterfall(ws, row_dims or col_dims, tooltip_measures, resolve_all, formulas or {})
    if waterfall is not None:
        return waterfall

    # Bars and a line on a dual axis (superstore_analysis: Profit bars, Sales line on its own
    # axis): Power BI's line and clustered column chart, the line on the secondary axis. It has
    # no horizontal form, so only a pair on Rows.
    combo = _bar_line_pair(ws, formulas or {}, date_fields)
    if combo is not None and col_dims:
        bars, line = (resolve_one(r) for r in combo)
        if bars is not None and line is not None and bars != line:
            return MappingDecision(
                visual_type="lineClusteredColumnComboChart",
                wells={role: fields for role, fields in {
                    "Category": col_dims, "Y": [bars], "Y2": [line], "Series": color_dims[:1],
                    "Tooltips": _dedup([f for f in tooltip_measures if f not in (bars, line)])}.items() if fields},
                rationale="Bars and a line on a dual axis -> line and clustered column chart.",
            )

    # A Measure Names/Measure Values sheet, a text/square mark, or a sheet with no axis -> table.
    # Tableau draws an axis only for a continuous field; with every Rows/Columns field discrete
    # (dimensions, a discrete measure or Index() as a header) the view is a grid of headers.
    no_axis = not shelf_measures or (
        all(r.role is TableauRole.DIMENSION for r in [*ws.rows, *ws.cols]) and not values_axis
    )
    # A list laid out on constant axes: rows headed by a dimension, the same MIN(-1) repeated across
    # Columns, each pane's marks showing one field as text (call_center's call log, hospitality's
    # reservation details). The constants only space the columns out; the text is the data.
    listed = (
        not values_axis and ws.mark_class in _SCATTER_MARKS
        and any(r.role is TableauRole.DIMENSION for r in [*ws.rows, *ws.cols])
        and all(_placeholder(r, formulas or {}) for r in [*ws.rows, *ws.cols] if r.role is TableauRole.MEASURE)
        and any(e.kind in ("text", "label") for e in ws.encodings)
    )
    if values_table or ws.mark_class in _TABLE_MARKS or no_axis or listed:
        # A text table shows its headers in shelf order, then its Text/Label fields in the cells;
        # a colour field is part of the view too.
        marks = [f for e in ws.encodings if e.kind in ("text", "label") for f in resolve_all([e.field])]
        # A crosstab: dimensions across Columns and a measure in each cell (its text, or a
        # highlight table's colour) -> a matrix, headers on both sides.
        _, color_measures = _split([f for e in ws.encodings if e.kind == "color" for f in resolve_all([e.field])])
        # A discrete measure on a shelf is a header (an Index() ordering rows): a cell value only
        # when nothing else is.
        cells = _dedup([f for f in [*marks, *color_measures] if f.kind is not FieldKind.COLUMN]) or shelf_measures
        share = resolve_one(ws.size_bar) if ws.size_bar is not None and ws.size_bar.table_calc == "pcto" else None
        if (share is not None and share in cells and ws.mark_class in ("Square", "Bar") and len(col_dims) == 1
                and quick_calcs.addressed_columns(ws, ws.size_bar.field, resolve) == col_dims):
            # Each mark as wide as its share of the row: the row is a bar cut into its Columns
            # members, a 100% stacked bar (sales_pipeline Partner: 21% No / 79% Yes).
            return MappingDecision(
                visual_type="hundredPercentStackedBarChart",
                wells={role: fields for role, fields in {
                    "Category": row_dims, "Series": col_dims, "Y": [share],
                    "Tooltips": [f for f in [*cells, *tooltip_measures] if f != share]}.items() if fields},
                rationale="Marks sized by their percent of the row's total across Columns -> 100% stacked bar.",
            )
        if col_dims and cells and not values_table:
            # A colour dimension (ATTR(Stage) per deal) is one more row header.
            rows = _dedup([*row_dims, *(f for f in color_dims if f not in col_dims)])
            wells = {"Rows": rows, "Columns": col_dims, "Values": cells}
            return MappingDecision(
                visual_type="pivotTable",
                wells={role: fields for role, fields in wells.items() if fields},
                rationale="Crosstab (dimensions on Columns, a measure per cell) -> matrix.",
            )
        headers = resolve_all(r for r in [*ws.rows, *ws.cols] if not (listed and _placeholder(r, formulas or {})))
        values = _dedup([*headers, *marks, *color_dims, *measure_values])
        if values:
            return MappingDecision(
                visual_type="tableEx",
                wells={"Values": values},
                rationale="Measure Values table or text/no-measure mark -> table.",
            )
        return _fallback(all_fields, features)

    # Measures on both Rows and Columns, no dimension there: Tableau's scatter plot.
    if row_measures and col_measures and not (row_dims or col_dims) and ws.mark_class in _SCATTER_MARKS:
        return _scatter(ws, col_measures, row_measures, color_dims, tooltip_measures, resolve_all)

    # A discrete measure on Rows or Columns (a rank, Index(), a formatted label: a measure pill
    # Tableau draws as headers) labels the rows; it is no axis. Charted, it took the values' place
    # (spend_analytics' top vendors: Y = Rank and a "$2.7M" label, the spend itself a tooltip).
    # It stays in the tooltips, like any measure the chart doesn't plot.
    labels = [f for f in resolve_all(r for r in [*ws.rows, *ws.cols] if r.role is TableauRole.DIMENSION)
              if f.kind is not FieldKind.COLUMN]
    if labels and [m for m in [*row_measures, *col_measures] if m not in labels]:
        row_measures = [m for m in row_measures if m not in labels]
        col_measures = [m for m in col_measures if m not in labels]

    # Several measures side by side on Columns, dimensions on Rows: Tableau draws a column of bars
    # per measure, each on its own axis, a row per member. That is a table of those measures: one
    # chart would put amounts, counts and percentages on a single axis. A dimension crossed with
    # them on Columns (Year * (Sales + Growth)) repeats the panes per member: a matrix.
    if col_measures and (row_dims or col_dims) and not row_measures and not _continuous_date(ws, date_fields):
        data = [r for r in ws.cols if not _placeholder(r, formulas or {})]
        if _axis_panes(data, ws.dual_axes.get("cols", [])) >= 2:
            _, measures = _split(_dedup(resolve_all(data)))
            measures = [m for m in measures if m not in tracks] or measures
            # Bars in each pane (sales_pipeline Stages and Size): data bars keep them bars.
            bars = ws.mark_class in ("Bar", "Automatic")
            if col_dims:
                wells = {"Rows": row_dims, "Columns": col_dims, "Values": measures}
                return MappingDecision(
                    visual_type="pivotTable",
                    wells={role: fields for role, fields in wells.items() if fields},
                    data_bars=bars,
                    rationale="Measures side by side, repeated per Columns dimension -> matrix.",
                )
            return MappingDecision(
                visual_type="tableEx",
                wells={"Values": _dedup([*row_dims, *measures])},
                data_bars=bars,
                rationale="Measures side by side on Columns (one axis each), dimensions on Rows -> table.",
            )

    # An unrecognized mark (e.g. Pie, Circle) has no deterministic rule -> hand to the router.
    if ws.mark_class not in _RECOGNIZED_MARKS:
        return _fallback(all_fields, features)

    # Tableau's Automatic mark is a line along a continuous date axis, bars otherwise.
    mark = "Line" if ws.mark_class == "Automatic" and _continuous_date(ws, date_fields) else ws.mark_class
    # A line through Measure Values across categories, no date in the view: Tableau's lollipop,
    # each stem drawn from the constant (MIN(0)) to the value. A bar per category says the same.
    dated = any(r.aggregation in _DATE_LEVEL_CODES for r in [*ws.rows, *ws.cols])
    if mark == "Line" and values_axis and len(plotted) < len(ws.measure_names) and not dated:
        mark = "Bar"
    # Tableau convention: cols = X axis, rows = Y axis. A measure on cols -> horizontal bars.
    horizontal = bool(col_measures) and not row_measures
    if horizontal:
        axis, values, trellis = row_dims, col_measures, col_dims
        visual_type = _HORIZONTAL_TYPE.get(mark, "clusteredBarChart")
    else:
        axis, values, trellis = col_dims, (row_measures or col_measures), row_dims
        visual_type = _VERTICAL_TYPE.get(mark, "clusteredColumnChart")
    if color_dims and len(values) == 1:
        # Tableau stacks split bars. With several measures the chart takes no legend (see
        # enforce_wells): stacked, it would pile the measures up instead (spend_analytics: the
        # current spend on top of the reference period's).
        visual_type = _STACKED_TYPE.get(visual_type, visual_type)

    # Trellis dims (a dimension sharing the measure's shelf) default to small multiples ("Rows");
    # a colour-encoding dimension becomes an overlaid legend series ("Series").
    # A measure on the other shelf (an Index() axis, a second measure) has no place in the chart:
    # it stays in the tooltips rather than vanishing.
    unplaced = [f for f in shelf_measures if f not in values]
    wells = {
        "Category": axis,
        "Y": values,
        "Rows": trellis,
        "Series": color_dims,
        "Tooltips": _dedup([f for f in [*unplaced, *tooltip_measures, *riders] if f not in values]),
    }
    wells = {name: fields for name, fields in wells.items() if fields}
    if not wells:
        return None

    # Tableau's shelf structure disambiguates this: a dimension on the measure's row shelf is a
    # small-multiples trellis (-> Rows); a colour-encoding dimension is a legend (-> Series). Both
    # are read deterministically, so this is a confident decision (not routed to the LLM).
    return MappingDecision(
        visual_type=visual_type,
        wells=wells,
        sort_field=values[0] if values else None,
        rationale="cols=X (Category), rows=Y; trellis dim -> Rows (small multiples), colour -> Series.",
    )


# Tableau date levels: truncations (tmn = month of each year) and date parts (mn = month).
_DATE_LEVEL_CODES = {"tyr", "tqr", "tmn", "twk", "tdy", "yr", "qr", "mn", "wk", "dy", "wd"}


def _axis_panes(refs: list[TableauFieldRef], folded: list[str]) -> int:
    """How many side-by-side axes a shelf's measures draw: one per measure, less each measure
    folded onto the one before it (a dual axis). Continuous dates are an axis of another kind."""

    measures = [r for r in refs if r.role is TableauRole.MEASURE and r.aggregation not in _DATE_LEVEL_CODES]
    raws = {r.raw for r in measures}
    return len(measures) - sum(1 for raw in folded if raw in raws)


# A constant calculation: 0, -1.5, MIN(1).
_CONSTANT = re.compile(r"^\s*(?:(?:MIN|MAX|AVG|ATTR)\s*\(\s*)?-?\d+(?:\.\d+)?\s*\)?\s*$", re.IGNORECASE)


def _placeholder(ref: TableauFieldRef, formulas: dict[str, str]) -> bool:
    """A constant on an axis (MIN(0), MIN(1)): a layout trick that positions shapes or labels,
    not data. SUM(1) counts rows (Number of Records), so a sum or count is never one."""

    formula = formulas.get(ref.field)
    return formula is not None and bool(_CONSTANT.match(formula)) and ref.aggregation not in ("sum", "cnt")


# A value that is the same at every mark of the view: a level-of-detail expression with no
# dimension ({FIXED : MAX(...)}, {MAX(...)}), or a window over the whole view (WINDOW_MAX(x)).
_VIEW_CONSTANT = re.compile(
    r"^\s*(?:\{(?:\s*FIXED\s*:|(?!\s*(?:FIXED|INCLUDE|EXCLUDE)\b)).*\}|(?:WINDOW_(?:MAX|MIN|SUM|AVG)|TOTAL)\s*\(.*\))\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _tracks(ws: TableauWorksheet, formulas: dict[str, str]) -> list[TableauFieldRef]:
    """The measures a dual axis draws only as a background "track" behind the real one.

    Tableau folds two measures onto one axis pair and lets each keep its own scale: a constant
    across the view (AVG(1), a dimensionless LOD such as {FIXED : MAX(...)}, WINDOW_MAX(x)) spans
    the full length behind each bar, a progress bar's track (call_center sentiment and SLA,
    medical inventory by week, web_traffic referral sites). Only the pair's other measure is data."""

    found: list[TableauFieldRef] = []
    for shelf, folded in ws.dual_axes.items():
        refs = ws.cols if shelf == "cols" else ws.rows
        for i, ref in enumerate(refs):
            if i == 0 or ref.raw not in folded:
                continue
            pair = [refs[i - 1], ref]
            constant = [r for r in pair if r.role is TableauRole.MEASURE and _constant_over_view(r, formulas)]
            if len(constant) == 1 and pair[0].field != pair[1].field:
                found.extend(constant)
    return found


def _bar_line_pair(
    ws: TableauWorksheet, formulas: dict[str, str], date_fields: frozenset[str],
) -> tuple[TableauFieldRef, TableauFieldRef] | None:
    """Two measures on a dual axis on Rows, one pane drawing bars and the other a line (an
    Automatic pane along a continuous date draws a line): (bars, line). A constant track is no
    pair (see :func:`_tracks`)."""

    def mark(ref: TableauFieldRef) -> str:
        drawn = ws.axis_marks.get(ref.raw, "")
        return ("Line" if _continuous_date(ws, date_fields) else "Bar") if drawn == "Automatic" else drawn

    folded = ws.dual_axes.get("rows", [])
    for i, ref in enumerate(ws.rows):
        if i == 0 or ref.raw not in folded:
            continue
        pair = [ws.rows[i - 1], ref]
        if (any(r.role is not TableauRole.MEASURE or _constant_over_view(r, formulas) for r in pair)
                or pair[0].field == pair[1].field):
            continue
        marks = [mark(r) for r in pair]
        if sorted(marks) == ["Bar", "Line"]:
            return pair[marks.index("Bar")], pair[marks.index("Line")]
    return None


def _constant_over_view(ref: TableauFieldRef, formulas: dict[str, str]) -> bool:
    if _placeholder(ref, formulas):
        return True
    formula = re.sub(r"//[^\n]*", "", formulas.get(ref.field) or "")
    return bool(formula.strip()) and bool(_VIEW_CONSTANT.match(formula))


def _continuous_date(ws: TableauWorksheet, date_fields: frozenset[str] = frozenset()) -> bool:
    """A date on Columns or Rows drawn as a continuous axis (green pill): a date level
    (``tmn:Order Date:qk``) or the exact date (``none:Order Date:qk``, a field of ``date_fields``;
    medical's inventory by week: one line per product in Tableau, drawn as columns)."""

    return any(r.role is TableauRole.MEASURE
               and (r.aggregation in _DATE_LEVEL_CODES or r.aggregation == "none" and r.field in date_fields)
               for r in [*ws.cols, *ws.rows])


def _map_filters(
    ws: TableauWorksheet,
    column_table: dict[str, str],
    measure_table: dict[str, str],
    display_names: dict[str, str],
    column_types: dict[tuple[str, str], PBIDataType],
    report: MigrationReport,
    formulas: dict[str, str] | None = None,
    untranslated: Collection[tuple[str, str]] = (),
) -> list[PBIFilter]:
    """The sheet's filters as visual-level filters: member lists typed as the model column is,
    Top/Bottom N ranked by the measure Tableau ranks by, and ranges of values. One that can't be
    expressed is reported, not guessed: the visual then shows more than the sheet did.
    ``untranslated``: (table, field) of the calculations left ``BLANK()``."""

    out: list[PBIFilter] = []
    skipped: list[str] = []
    for flt in ws.filters:
        field = _resolve_field(flt.field, column_table, measure_table, display_names)
        name = display_names.get(flt.field.field, flt.field.field)
        ranked = _table_calc_top(ws, flt, formulas or {}, column_table, measure_table, display_names)
        if ranked is not None:
            out.append(ranked)
            continue
        if flt.kind == "interval" and field is not None:
            interval = _interval(flt, field, column_types, untranslated)
            if isinstance(interval, str):
                skipped.append(f"{name} ({interval})")
            else:
                out.append(interval)
            continue
        if field is None or field.kind is not FieldKind.COLUMN:
            skipped.append(f"{name} (not a column of the model)")
            continue
        if flt.field.aggregation in date_levels.FILTER_LEVELS and flt.kind in ("include", "exclude", "between"):
            # MONTH(Date) = 7: Tableau lists the part's numbers; filter the number column.
            number = date_levels.level_column(name, date_levels.FILTER_LEVELS[flt.field.aggregation])
            field = PBIFieldRef(entity=column_table[number], property=number,
                                kind=FieldKind.COLUMN) if number in column_table else None
            if field is None:
                skipped.append(f"{name} (filters its {flt.field.aggregation} level)")
                continue
        elif flt.field.aggregation not in ("none", "attr"):
            skipped.append(f"{name} (filters its {flt.field.aggregation} level)")
            continue
        if flt.kind in ("top", "bottom"):
            order_by = _ranking_field(flt.by or "", column_table, measure_table, display_names)
            if order_by is None or not flt.count:
                skipped.append(f"{name} ({flt.kind} {flt.count} by {flt.by}: ranking not migrated)")
                continue
            out.append(PBIFilter(field=field, kind=flt.kind, count=flt.count, order_by=order_by))
            continue
        data_type = column_types.get((field.entity, field.property), PBIDataType.STRING)
        if flt.kind == "range":
            if data_type is not PBIDataType.DATE_TIME or not (flt.low and flt.high):
                skipped.append(f"{name} (a date range on a {data_type.value} column)")
                continue
            # sales_growth "Last 3 years" as of 2018-08-31: 2016-01-01 <= date < 2019-01-01.
            bounds = [f"datetime'{flt.low}T00:00:00'", f"datetime'{flt.high}T00:00:00'"]
            out.append(PBIFilter(field=field, kind="range", values=bounds))
            continue
        values = [_filter_literal(m, data_type) for m in flt.members]
        if not values or any(v is None for v in values):
            skipped.append(f"{name} (values {flt.members[:3]} don't fit its {data_type.value} column)")
            continue
        out.append(PBIFilter(field=field, kind=flt.kind, values=[v for v in values if v is not None]))
    if skipped:
        report.add(IssueSeverity.WARNING, "visual", ws.name,
                   "Filters not migrated, so the visual shows more than the sheet: " + "; ".join(skipped) + ".")
    return out


def _interval(
    flt: TableauFilter,
    field: PBIFieldRef,
    column_types: dict[tuple[str, str], PBIDataType],
    untranslated: Collection[tuple[str, str]],
) -> PBIFilter | str:
    """A range of values as a filter on the column or the measure, or why it can't be one.

    Tableau tests a raw field row by row, and an aggregate once per mark. Power BI does the same:
    a filter on a column tests rows, one on a measure each point the visual draws."""

    per_row = flt.field.aggregation in ("none", "attr")
    if per_row != (field.kind is FieldKind.COLUMN):
        return f"a range of its {flt.field.aggregation} values"
    if (field.entity, field.property) in untranslated:
        return "a range of a calculation that isn't translated"  # BLANK(): it could hide everything
    if flt.keeps_null:
        return "a range that keeps nulls too"
    data_type = column_types.get((field.entity, field.property), PBIDataType.STRING) if per_row else None
    low = _bound(flt.low, data_type, up=False) if flt.low else None
    high = _bound(flt.high, data_type, up=True) if flt.high else None
    if (flt.low and low is None) or (flt.high and high is None):
        return f"a range of {flt.low} to {flt.high}" + (f" on a {data_type.value} column" if data_type else "")
    if low and high:
        return PBIFilter(field=field, kind="between", values=[low, high])
    return PBIFilter(field=field, kind="at_least" if low else "at_most", values=[low or high or ""])


_BOUND_DIGITS = 10


def _bound(text: str, data_type: PBIDataType | None, up: bool) -> str | None:
    """One end of a range as a PBIR literal; ``data_type`` is None for a measure.

    Tableau saves a slider's end as the exact value of the mark at that end, and Power BI's sum of
    the same rows can differ in the last digit: a long fraction is rounded outwards, so that mark
    stays (Book1: New Brunswick, the lowest profit ratio on the map)."""

    if _TABLEAU_DATE.match(text):
        return _filter_literal(text, PBIDataType.DATE_TIME) if data_type in (None, PBIDataType.DATE_TIME) else None
    try:
        number = Decimal(repr(float(text)))
    except ValueError:
        return None
    if not number.is_finite():
        return None
    if data_type is PBIDataType.INT64:  # whole numbers from 1.5 up are those from 2 up
        return f"{number.to_integral_value(ROUND_FLOOR if up else ROUND_CEILING)}L"
    if data_type not in (None, PBIDataType.DOUBLE, PBIDataType.DECIMAL):
        return None
    if len(number.as_tuple().digits) > _BOUND_DIGITS:
        last_digit = Decimal(1).scaleb(number.adjusted() - _BOUND_DIGITS + 1)
        number = number.quantize(last_digit, ROUND_CEILING if up else ROUND_FLOOR)
    return f"{number:f}D"


# A rank of the marks (RANK_UNIQUE(ZN([Spend]), 'desc')) or their position (INDEX()).
_RANK_CALC = re.compile(r"^\s*RANK(?:_DENSE|_MODIFIED|_UNIQUE)?\s*\((.*?)(?:,\s*'(asc|desc)'\s*)?\)\s*$",
                        re.IGNORECASE | re.DOTALL)
_INDEX_CALC = re.compile(r"^\s*INDEX\s*\(\s*\)\s*$", re.IGNORECASE)
_ZN = re.compile(r"^\s*ZN\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)


def _table_calc_top(
    ws: TableauWorksheet,
    flt: TableauFilter,
    formulas: dict[str, str],
    column_table: dict[str, str],
    measure_table: dict[str, str],
    display_names: dict[str, str],
) -> PBIFilter | None:
    """A filter keeping ranks 1 to N of a table calculation, as the Top N it is.

    Tableau's Top N idiom on a computed rank: a filter keeping 1..N of RANK(x) (spend_analytics:
    top 8 vendors by spend) or of INDEX() over marks sorted by a measure (web_traffic: the first
    15 sources by sessions). The rank runs along one column, so it is that column's Top N by x
    (Bottom N for an ascending rank). Power BI ties at the Nth place in both."""

    formula = formulas.get(flt.field.field) or ""
    members = sorted(int(m) for m in flt.members if m is not None and re.fullmatch(r"\d+", m))
    if flt.kind != "include" or not members or members != list(range(1, len(members) + 1)) \
            or len(members) != len(flt.members):
        return None

    def resolve(ref: TableauFieldRef) -> PBIFieldRef | None:
        return _resolve_field(ref, column_table, measure_table, display_names)

    along = quick_calcs.addressed_columns(ws, flt.field.field, resolve)
    if len(along) != 1:
        return None
    if (rank := _RANK_CALC.match(formula)) is not None:
        argument = rank.group(1)
        while (zn := _ZN.match(argument)) is not None:  # ZN(x) ranks as x: a null ranks last either way
            argument = zn.group(1)
        order_by = _ranking_field(argument, column_table, measure_table, display_names)
        descending = (rank.group(2) or "desc").lower() == "desc"
    elif _INDEX_CALC.match(formula):
        sort = next((s for s in ws.sorts if s.by is not None and resolve(s.dimension) == along[0]), None)
        order_by = resolve(sort.by) if sort is not None and sort.by is not None else None
        descending = sort is not None and sort.direction == "desc"
    else:
        return None
    if order_by is None or order_by.kind is FieldKind.COLUMN:
        return None
    return PBIFilter(field=along[0], kind="top" if descending else "bottom", count=len(members), order_by=order_by)


_RANKING = re.compile(r"^\s*(SUM|AVG|MIN|MAX|COUNT|COUNTD|MEDIAN)\s*\(\s*\[([^\[\]]+)\]\s*\)\s*$", re.IGNORECASE)
_RANKING_AGGREGATIONS = {"SUM": "sum", "AVG": "avg", "MIN": "min", "MAX": "max", "COUNT": "cnt",
                         "COUNTD": "cntd", "MEDIAN": "median"}


def _ranking_field(expression: str, column_table, measure_table, display_names) -> PBIFieldRef | None:
    """What a Top N filter ranks by: ``SUM([Sales])`` (an aggregation) or ``[Profit Ratio]`` (a
    calculation, a measure of the model)."""

    match = _RANKING.match(expression)
    if match:
        ref = TableauFieldRef(field=match.group(2), aggregation=_RANKING_AGGREGATIONS[match.group(1).upper()],
                              role=TableauRole.MEASURE)
    elif (bare := re.match(r"^\s*\[([^\[\]]+)\]\s*$", expression)) is not None:
        ref = TableauFieldRef(field=bare.group(1), aggregation="usr", role=TableauRole.MEASURE)
    else:
        return None
    field = _resolve_field(ref, column_table, measure_table, display_names)
    return field if field is not None and field.kind is not FieldKind.COLUMN else None


_TABLEAU_DATE = re.compile(r"^#(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}:\d{2}))?(?:\.\d+)?#$")


def _filter_literal(member: str | None, data_type: PBIDataType) -> str | None:
    """A Tableau filter member as a PBIR literal of the column's type; None if it isn't one."""

    if member is None:
        return "null"
    text = member[1:-1].replace('""', '"') if len(member) >= 2 and member[0] == member[-1] == '"' else member
    if data_type is PBIDataType.STRING:
        return "'" + text.replace("'", "''") + "'"
    if data_type is PBIDataType.BOOLEAN:
        return text.lower() if text.lower() in ("true", "false") else None
    if data_type is PBIDataType.INT64:
        return f"{int(text)}L" if re.fullmatch(r"-?\d+", text) else None
    if data_type in (PBIDataType.DOUBLE, PBIDataType.DECIMAL):
        return f"{float(text)!r}D" if re.fullmatch(r"-?\d+(\.\d+)?([eE]-?\d+)?", text) else None
    if data_type is PBIDataType.DATE_TIME:
        date = _TABLEAU_DATE.match(text)
        return f"datetime'{date.group(1)}T{date.group(2) or '00:00:00'}'" if date else None
    return None


_NEGATED_FIELD = re.compile(r"^\s*-\s*\[([^\[\]]+)\]\s*$")


def _waterfall(ws, axis, tooltip_measures, resolve_all, formulas: dict[str, str]) -> MappingDecision | None:
    """Tableau has no waterfall mark; its recipe draws Gantt bars at the running total
    (``RUNNING_SUM([X])`` on the measure shelf), each sized by the negated step (Size: ``-[X]``)
    so it hangs down to the previous total. Power BI's waterfall takes the step itself: X."""

    if ws.mark_class != "GanttBar" or not axis:
        return None
    for enc in ws.encodings:
        match = _NEGATED_FIELD.match(formulas.get(enc.field.field, "")) if enc.kind == "size" else None
        if match is None:
            continue
        step = resolve_all([TableauFieldRef(field=match.group(1), aggregation="sum", role=TableauRole.MEASURE)])
        if step:
            return MappingDecision(
                visual_type="waterfallChart",
                wells={"Category": axis[:1], "Y": step[:1],
                       "Tooltips": [f for f in tooltip_measures if f not in step[:1]]},
                rationale="Gantt bars sized by -[X] along a dimension: Tableau's waterfall -> waterfall of X.",
            )
    return None


def _scatter(
    ws: TableauWorksheet,
    x: list[PBIFieldRef],
    y: list[PBIFieldRef],
    color_dims: list[PBIFieldRef],
    tooltip_measures: list[PBIFieldRef],
    resolve_all,
) -> MappingDecision:
    """A scatter plot: the first measure on Columns is X, on Rows is Y. A mark per value of the
    Detail dimension (Category), split by Colour (Series), sized by Size. Without a Detail
    dimension Tableau draws one mark, the totals, and so does Power BI.

    Several measures on a shelf (side-by-side panes, ``A + B``) have one axis here: Y prefers a
    measure that isn't X, and the rest stay in the tooltips rather than vanishing."""

    detail, _ = _split([f for e in ws.encodings if e.kind == "lod" for f in resolve_all([e.field])])
    _, size = _split([f for e in ws.encodings if e.kind == "size" for f in resolve_all([e.field])])
    y_axis = [next((f for f in y if f not in x[:1]), y[0])]
    placed = x[:1] + y_axis
    wells = {"X": x[:1], "Y": y_axis, "Category": detail[:1], "Series": color_dims[:1], "Size": size[:1],
             "Tooltips": _dedup([f for f in [*x, *y, *tooltip_measures] if f not in placed])}
    return MappingDecision(
        visual_type="scatterChart",
        wells={role: fields for role, fields in wells.items() if fields},
        rationale="Measures on both Rows and Columns -> scatter (Detail -> Category, Colour -> Series).",
    )


def _missing_required(visual_type: str, wells: dict[str, list[PBIFieldRef]]) -> list[str]:
    spec = VISUAL_CATALOG.get(visual_type)
    return [role for role in spec.required if not wells.get(role)] if spec else []


def _without_required_roles(wells: dict[str, list[PBIFieldRef]]) -> MappingDecision:
    """What shows a visual's migrated fields when its required roles can't be filled: a card for
    measures alone, else a table of everything."""

    fields = _dedup([f for role_fields in wells.values() for f in role_fields])
    if fields and all(f.kind is not FieldKind.COLUMN for f in fields):
        return MappingDecision(visual_type="cardVisual", wells={"Data": fields})
    return MappingDecision(visual_type="tableEx", wells={"Values": fields})


def _worksheet_features(
    ws: TableauWorksheet,
    row_dims: list[PBIFieldRef],
    col_dims: list[PBIFieldRef],
    row_measures: list[PBIFieldRef],
    col_measures: list[PBIFieldRef],
    color_dims: list[PBIFieldRef],
) -> dict:
    """Compact, LLM-friendly summary of a worksheet's shelves for a router to reason over."""

    def names(fields: list[PBIFieldRef]) -> list[str]:
        return [f.property for f in fields]

    return {
        "mark_class": ws.mark_class,
        "row_dims": names(row_dims),
        "col_dims": names(col_dims),
        "row_measures": names(row_measures),
        "col_measures": names(col_measures),
        "color_dims": names(color_dims),
    }


def _split(fields: list[PBIFieldRef]) -> tuple[list[PBIFieldRef], list[PBIFieldRef]]:
    """Partition resolved fields into (dimensions, measures)."""

    dims = [f for f in fields if f.kind is FieldKind.COLUMN]
    measures = [f for f in fields if f.kind is not FieldKind.COLUMN]
    return dims, measures


def _dedup(fields: list[PBIFieldRef]) -> list[PBIFieldRef]:
    """Drop duplicate field references, preserving order."""

    seen: set[tuple[str, str, FieldKind, int | None]] = set()
    out: list[PBIFieldRef] = []
    for f in fields:
        key = (f.entity, f.property, f.kind, f.function)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def _map_geographic(
    all_fields: list[PBIFieldRef], tooltip_measures: list[PBIFieldRef]
) -> MappingDecision | None:
    """Build an azureMap: dimensions become the location, the first measure sizes the points,
    the Tooltip shelf's measures go in Tooltips."""

    dims, measures = _split(all_fields)
    if measures:  # locate by the measure's own table when it has places (call_center: the calls'
        dims = [d for d in dims if d.entity == measures[0].entity] or dims  # State, not a shapefile's)
    if not dims:
        return None
    wells: dict[str, list[PBIFieldRef]] = {"Category": dims}
    if measures:
        wells["Size"] = [measures[0]]
    tips = [f for f in tooltip_measures if f not in wells.get("Size", [])]
    if tips:
        wells["Tooltips"] = tips
    return MappingDecision(
        visual_type="azureMap",
        wells=wells,
        rationale="Geographic worksheet -> azureMap (location = dimensions, measure = size).",
    )


def _fallback(all_fields: list[PBIFieldRef], features: dict) -> MappingDecision | None:
    """A worksheet no rule could map: hand its resolved fields to the router, else skip."""

    if not all_fields:
        return None
    return MappingDecision(
        visual_type="",
        ambiguity=Ambiguity(
            reasons=["no deterministic rule matched this worksheet"],
            candidates=list(_FALLBACK_CANDIDATES),
            available_fields=all_fields,
            features=features,
        ),
    )


def _resolve_field(
    ref: TableauFieldRef,
    column_table: dict,
    measure_table: dict[str, str],
    display_names: dict,
) -> PBIFieldRef | None:
    """``column_table`` and ``display_names`` are keyed by name and by (datasource, name)."""

    name, ds = ref.field, ref.datasource
    display = display_names.get((ds, name)) or display_names.get(name, name)

    def table_of(column: str) -> str | None:  # the field's own datasource first
        return column_table.get((ds, column)) or column_table.get(column)

    counted = counted_table(ref)
    if counted is not None:  # Tableau's "<table> (Count)": the COUNTROWS measure the model mapper adds
        measure = row_count_measure_name(counted)
        if measure not in measure_table:
            return None
        return PBIFieldRef(entity=measure_table[measure], property=measure, kind=FieldKind.MEASURE)

    if display in measure_table:
        return PBIFieldRef(entity=measure_table[display], property=display, kind=FieldKind.MEASURE)

    if ref.aggregation in date_levels.SHELF_CODES:  # MONTH(Order Date): its level column
        level = date_levels.level_column(display, ref.aggregation)
        if (table := table_of(level)) is not None:
            return PBIFieldRef(entity=table, property=level, kind=FieldKind.COLUMN)

    for column in (display, name):
        table = table_of(column)
        if table is None:
            continue
        func = _AGG_FUNCTION.get(ref.aggregation)
        if func is not None:
            return PBIFieldRef(entity=table, property=column, kind=FieldKind.AGGREGATION, function=func)
        return PBIFieldRef(entity=table, property=column, kind=FieldKind.COLUMN)

    return None
