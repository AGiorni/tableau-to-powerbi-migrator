"""Tests for visual mapping (worksheet -> page/visual) and PBIR visual JSON emission."""

from __future__ import annotations

import pytest

from t2pbi.emit.pbir_writer import build_visual_json
from t2pbi.ingest import load_workbook
from t2pbi.ir.powerbi_ir import FieldKind, PBIFieldRef, PBIReportPage, PBIVisual
from t2pbi.ir.tableau_ir import TableauFieldRef, TableauRole, TableauWorksheet
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import map_visuals
from t2pbi.parse import parse_workbook


@pytest.fixture
def book1(book1_twb):
    """Book1 parsed, with its report pages keyed by display name, and each sheet on the dashboard
    (no page of its own) keyed by its name to a page holding just its visual there."""

    workbook = parse_workbook(load_workbook(book1_twb))
    model = map_model(workbook, MigrationReport()).model
    pages = map_visuals(workbook, model, MigrationReport())
    by_name = {p.display_name: p for p in pages}
    for page in pages:
        for visual in page.visuals:
            if visual.source_sheet and visual.source_sheet not in by_name:
                by_name[visual.source_sheet] = PBIReportPage(name=page.name, display_name=visual.source_sheet,
                                                             visuals=[visual])
    return workbook, by_name


def test_visual_json_shapes_match_reference():
    visual = PBIVisual(
        name="v1",
        visual_type="clusteredColumnChart",
        wells={
            "Category": [PBIFieldRef(entity="Orders", property="Category")],
            "Y": [PBIFieldRef(entity="Orders", property="Sales", kind=FieldKind.AGGREGATION, function=0)],
        },
    )
    j = build_visual_json(visual)

    assert j["visual"]["visualType"] == "clusteredColumnChart"
    cat = j["visual"]["query"]["queryState"]["Category"]["projections"][0]
    assert cat["field"]["Column"]["Property"] == "Category"
    assert cat["queryRef"] == "Orders.Category"
    assert cat["active"] is True

    y = j["visual"]["query"]["queryState"]["Y"]["projections"][0]
    assert y["field"]["Aggregation"]["Function"] == 0
    assert y["queryRef"] == "Sum(Orders.Sales)"
    assert y["nativeQueryRef"] == "Sum of Sales"


@pytest.mark.parametrize(("visual_type", "active"), [("columnChart", [True, True]), ("azureMap", [True, None])])
def test_nested_category_fields_are_expanded_except_on_maps(visual_type, active):
    # web_traffic: with only the outer field active, a constant header over the months drew one bar.
    visual = PBIVisual(name="v1", visual_type=visual_type, wells={
        "Category": [PBIFieldRef(entity="T", property="Header"), PBIFieldRef(entity="T", property="Month")]})
    projections = build_visual_json(visual)["visual"]["query"]["queryState"]["Category"]["projections"]

    assert [p.get("active") for p in projections] == active


def test_a_bar_table_formats_each_measure_with_data_bars():
    # sales_pipeline Stages and Size: a column of bars per measure, beside the stage names.
    from t2pbi.ir.powerbi_ir import FieldKind

    visual = PBIVisual(name="v1", visual_type="tableEx", data_bars=True, wells={"Values": [
        PBIFieldRef(entity="T", property="Stage"),
        PBIFieldRef(entity="T", property="Amount", kind=FieldKind.AGGREGATION, function=0),
        PBIFieldRef(entity="T", property="Deals", kind=FieldKind.MEASURE),
    ]})
    body = build_visual_json(visual)["visual"]

    entries = body["objects"]["columnFormatting"]
    assert [e["selector"]["metadata"] for e in entries] == ["Sum(T.Amount)", "T.Deals"]
    assert set(entries[0]["properties"]["dataBars"]) >= {"positiveColor", "negativeColor", "hideText"}
    assert "objects" not in build_visual_json(visual.model_copy(update={"data_bars": False}))["visual"]


def test_visual_title_emitted_from_name():
    visual = PBIVisual(
        name="v1",
        visual_type="clusteredColumnChart",
        title="Sales by Category",
        wells={"Category": [PBIFieldRef(entity="Orders", property="Category")]},
    )
    title = build_visual_json(visual)["visual"]["visualContainerObjects"]["title"][0]
    assert title["properties"]["text"]["expr"]["Literal"]["Value"] == "'Sales by Category'"


def test_measure_field_expr():
    visual = PBIVisual(
        name="v",
        visual_type="clusteredColumnChart",
        wells={"Y": [PBIFieldRef(entity="Orders", property="Profit Ratio", kind=FieldKind.MEASURE)]},
    )
    y = build_visual_json(visual)["visual"]["query"]["queryState"]["Y"]["projections"][0]
    assert y["field"]["Measure"]["Property"] == "Profit Ratio"
    assert y["queryRef"] == "Orders.Profit Ratio"


def test_map_visuals_book1(book1):
    _, by_name = book1

    # Each page has one visual; at least the two bar/area sheets mapped.
    assert "Sales by Category" in by_name

    sales_cat = by_name["Sales by Category"].visuals[0]
    assert sales_cat.visual_type == "stackedAreaChart"  # Tableau stacks area marks by default
    # cols=MONTH(Order Date), continuous -> its month-start column on the X axis (Category well);
    # rows Sales -> Y; Category dim -> Rows (small multiples).
    assert {f.property for f in sales_cat.wells.get("Category", [])} == {"Order Date Month Start"}
    assert any(
        f.property == "Sales" and f.kind is FieldKind.AGGREGATION
        for f in sales_cat.wells.get("Y", [])
    )
    assert {f.property for f in sales_cat.wells.get("Rows", [])} == {"Category"}

    # Profit-ratio-by-city: measure on cols -> horizontal bar, City on the axis.
    city = by_name["Tooltip: Profit Ratio by City"].visuals[0]
    assert city.visual_type == "clusteredBarChart"
    assert {f.property for f in city.wells.get("Category", [])} == {"City"}


def test_dashboard_page_with_slicers_book1(book1):
    workbook, by_name = book1
    # Dashboard zones are parsed: worksheets + filter cards.
    dash = workbook.dashboards[0]
    assert dash.name == "Executive Overview"
    assert any(z.kind == "worksheet" for z in dash.zones)
    assert any(z.kind == "filter" for z in dash.zones)

    assert "Executive Overview" in by_name

    exec_page = by_name["Executive Overview"]
    slicers = [v for v in exec_page.visuals if v.visual_type == "slicer"]
    # Column filters become slicers; the profit-ratio measure filter does not.
    assert {v.title for v in slicers} == {"Country/Region", "Order Date"}
    for slicer in slicers:
        assert set(slicer.wells) == {"Values"}

    # Embedded worksheet visuals are repositioned to their zone, not the full-page box.
    charts = [v for v in exec_page.visuals if v.visual_type != "slicer"]
    assert charts and any(v.x > 100 for v in charts)


def test_kpi_measure_values_table_book1(book1):
    workbook, by_name = book1
    kpi_ws = next(w for w in workbook.worksheets if w.name == "Key Performance Indicators")
    assert kpi_ws.measure_names  # measures captured from the Measure Names filter

    assert "Key Performance Indicators" in by_name

    kpi = by_name["Key Performance Indicators"].visuals[0]
    assert kpi.visual_type == "tableEx"
    props = {f.property for f in kpi.wells["Values"]}
    assert {"Discount", "Profit", "Sales", "profit ratio"} <= props


def test_map_geographic_worksheet_book1(book1):
    workbook, by_name = book1
    geo = next(w for w in workbook.worksheets if w.name == "profit ratio by geography")
    assert geo.is_map

    assert "profit ratio by geography" in by_name

    geo_visual = by_name["profit ratio by geography"].visuals[0]
    assert geo_visual.visual_type == "azureMap"
    assert {f.property for f in geo_visual.wells["Category"]} >= {"State/Province"}
    assert geo_visual.wells.get("Size")  # a measure sizes the map




# ------------------------------------------------------------------------------------------------
# Rules read from the worksheet (moved from what the refinement agent fixed). Each is stated in
# Tableau's terms, so the synthetic sheets below exercise it apart from Book1.
# ------------------------------------------------------------------------------------------------


def _sheet(**fields) -> TableauWorksheet:
    return TableauWorksheet(name=fields.pop("name", "S"), datasource_names=["ds"], **fields)


def _ref(text: str) -> TableauFieldRef:
    agg, name, role = text.split(":")
    return TableauFieldRef(field=name, aggregation=agg, role=TableauRole.MEASURE if role == "qk" else TableauRole.DIMENSION)


def _orders_model():
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIModel, PBITable

    columns = [PBIColumn(name=n, data_type="string", source_column=n) for n in ("Region", "Segment", "Order Date")]
    columns += [PBIColumn(name=n, data_type="double", source_column=n) for n in ("Sales", "Profit")]
    return PBIModel(name="M", tables=[PBITable(name="Orders", columns=columns)])


def _map(*sheets, dashboards=()):
    from t2pbi.ir.tableau_ir import TableauWorkbook

    workbook = TableauWorkbook(source_name="W", worksheets=list(sheets), dashboards=list(dashboards))
    report = MigrationReport()
    pages = map_visuals(workbook, _orders_model(), report)
    return {p.display_name: p for p in pages}, report


def _roles(visual) -> dict[str, list[str]]:
    return {role: [f.property for f in fields] for role, fields in visual.wells.items()}


def test_tableaus_waterfall_recipe_maps_to_a_waterfall_of_the_step():
    # Tableau has no waterfall mark: Gantt bars at RUNNING_SUM([X]), sized by -[X] (spend_analytics).
    from t2pbi.ir.powerbi_ir import PBIMeasure
    from t2pbi.ir.tableau_ir import (
        TableauCalculatedField,
        TableauDatasource,
        TableauEncoding,
        TableauWorkbook,
    )

    calcs = [TableauCalculatedField(name="[Calc_run]", caption="Running", formula="RUNNING_SUM(SUM([Sales]))"),
             TableauCalculatedField(name="[Calc_neg]", caption="Neg", formula="-[Sales]")]
    sheet = _sheet(name="wf", mark_class="GanttBar", cols=[_ref("none:Region:nk")], rows=[_ref("usr:Calc_run:qk")],
                   encodings=[TableauEncoding(kind="size", field=_ref("usr:Calc_neg:qk"))])
    gantt = sheet.model_copy(update={"name": "gantt", "encodings": []})  # no -[X] size: not a waterfall
    workbook = TableauWorkbook(source_name="W", worksheets=[sheet, gantt],
                               datasources=[TableauDatasource(name="ds", calculated_fields=calcs)])
    model = _orders_model()
    model.tables[0].measures = [PBIMeasure(name="Running", expression="1"), PBIMeasure(name="Neg", expression="1")]

    pages = {p.display_name: p for p in map_visuals(workbook, model, MigrationReport())}

    waterfall = pages["wf"].visuals[0]
    assert waterfall.visual_type == "waterfallChart"
    assert _roles(waterfall) == {"Category": ["Region"], "Y": ["Sales"]}
    assert waterfall.wells["Y"][0].function == 0  # SUM of the step
    assert "gantt" not in pages  # unmatched without a router, as before


def test_a_measure_the_chart_cannot_place_stays_in_its_tooltips():
    # sales_summary: a line of Sales on Rows along a measure on Columns (Index()): the Columns
    # measure was dropped without a trace.
    line = _sheet(name="line", mark_class="Line", cols=[_ref("none:Region:nk"), _ref("sum:Profit:qk")],
                  rows=[_ref("sum:Sales:qk")])
    pages, _ = _map(line)
    assert _roles(pages["line"].visuals[0]) == {"Category": ["Region"], "Y": ["Sales"], "Tooltips": ["Profit"]}


def test_a_text_table_shows_its_text_and_colour_fields():
    # A Text mark puts its numbers on the Text encoding: the table lost them (account_management,
    # hr_attrition, web_traffic...), and the colour field too.
    from t2pbi.ir.tableau_ir import TableauEncoding

    table = _sheet(name="t", mark_class="Text", rows=[_ref("none:Region:nk")],
                   encodings=[TableauEncoding(kind="text", field=_ref("sum:Sales:qk")),
                              TableauEncoding(kind="text", field=_ref("none:Order Date:nk")),
                              TableauEncoding(kind="color", field=_ref("none:Segment:nk"))])
    pages, _ = _map(table)
    assert pages["t"].visuals[0].visual_type == "tableEx"
    assert _roles(pages["t"].visuals[0])["Values"] == ["Region", "Sales", "Order Date", "Segment"]


def test_an_automatic_mark_along_a_continuous_date_is_a_line():
    # australian_skills "The Crossover": Automatic mark, continuous month on Columns -> Tableau draws lines.
    from t2pbi.ir.tableau_ir import TableauEncoding

    over_time = _sheet(name="time", cols=[_ref("tmn:Order Date:qk")], rows=[_ref("sum:Sales:qk")],
                       encodings=[TableauEncoding(kind="color", field=_ref("none:Segment:nk"))])
    by_year = _sheet(name="years", cols=[_ref("yr:Order Date:ok")], rows=[_ref("sum:Sales:qk")])  # discrete
    by_region = _sheet(name="regions", cols=[_ref("none:Region:nk")], rows=[_ref("sum:Sales:qk")])
    pages, _ = _map(over_time, by_year, by_region)
    assert pages["time"].visuals[0].visual_type == "lineChart"  # split by colour: lines, not stacked
    assert pages["years"].visuals[0].visual_type == "clusteredColumnChart"
    assert pages["regions"].visuals[0].visual_type == "clusteredColumnChart"


def test_bars_split_by_a_colour_dimension_stack_as_tableau_does():
    from t2pbi.ir.tableau_ir import TableauEncoding

    split = _sheet(name="split", mark_class="Bar", cols=[_ref("none:Region:nk")], rows=[_ref("sum:Sales:qk")],
                   encodings=[TableauEncoding(kind="color", field=_ref("none:Segment:nk"))])
    plain = _sheet(name="plain", mark_class="Bar", cols=[_ref("none:Region:nk")], rows=[_ref("sum:Sales:qk")])
    sideways = split.model_copy(update={"name": "sideways", "cols": split.rows, "rows": split.cols})
    pages, _ = _map(split, plain, sideways)
    assert pages["split"].visuals[0].visual_type == "columnChart"  # stacked column
    assert pages["sideways"].visuals[0].visual_type == "barChart"  # stacked bar
    assert pages["plain"].visuals[0].visual_type == "clusteredColumnChart"  # nothing to stack


def test_the_tooltip_shelf_title_and_default_sort_come_from_the_sheet():
    from t2pbi.ir.tableau_ir import TableauEncoding

    sheet = _sheet(mark_class="Line", cols=[_ref("none:Order Date:nk")], rows=[_ref("sum:Sales:qk")],
                   title="Sales over time",
                   encodings=[TableauEncoding(kind="tooltip", field=_ref("sum:Profit:qk")),
                              TableauEncoding(kind="tooltip", field=_ref("none:Region:nk"))])
    visual = _map(sheet)[0]["S"].visuals[0]
    assert visual.title == "Sales over time"
    assert _roles(visual)["Tooltips"] == ["Profit"]  # Power BI tooltips take measures
    # No sort in Tableau: its default, the axis dimension in its own order.
    assert (visual.sort_field.property, visual.sort_descending) == ("Order Date", False)


def test_the_sheets_own_sort_wins():
    from t2pbi.ir.tableau_ir import TableauSort

    sheet = _sheet(mark_class="Bar", rows=[_ref("none:Region:nk")], cols=[_ref("sum:Sales:qk")],
                   sorts=[TableauSort(dimension=_ref("none:Region:nk"), by=_ref("sum:Sales:qk"), direction="desc")])
    visual = _map(sheet)[0]["S"].visuals[0]
    assert (visual.sort_field.property, visual.sort_descending) == ("Sales", True)


def test_a_viz_in_tooltip_sheet_is_a_tooltip_page_linked_from_every_copy_of_its_host():
    from t2pbi.ir.tableau_ir import TableauDashboard, TableauDashboardZone

    host = _sheet(name="host", mark_class="Bar", cols=[_ref("none:Region:nk")], rows=[_ref("sum:Sales:qk")],
                  tooltip_sheets=["tip"])
    tip = _sheet(name="tip", mark_class="Bar", cols=[_ref("none:Segment:nk")], rows=[_ref("sum:Profit:qk")])
    dashboard = TableauDashboard(name="dash", worksheet_names=["host"],
                                 zones=[TableauDashboardZone(kind="worksheet", worksheet="host", w=50000, h=50000)])
    pages, _ = _map(host, tip, dashboards=[dashboard])

    page = pages["tip"]
    assert (page.tooltip, page.width, page.height) == (True, 320, 240)
    assert (page.visuals[0].x, page.visuals[0].width) == (0.0, 320.0)
    assert "host" not in pages  # on the dashboard: a visual there, no page of its own
    assert pages["dash"].visuals[0].tooltip_page == page.name  # the dashboard's copy hovers

    alone, _ = _map(host, tip)  # on no dashboard: its own page hovers
    assert alone["host"].visuals[0].tooltip_page == alone["tip"].name


def test_the_report_opens_on_its_first_page_people_see_not_a_tooltip_page():
    from t2pbi.emit.pbip_assembler import _pages

    tip = PBIReportPage(name="t" * 20, display_name="Tooltip: Profit", tooltip=True)
    dash = PBIReportPage(name="d" * 20, display_name="Overview")
    sheet = PBIReportPage(name="s" * 20, display_name="Sales")

    meta = _pages([tip, dash, sheet])
    assert meta["pageOrder"] == [tip.name, dash.name, sheet.name] and meta["activePageName"] == dash.name
    assert _pages([tip])["activePageName"] == tip.name  # nothing else to open on


def test_a_tableau_row_count_becomes_a_countrows_measure(book1_twb):
    workbook = parse_workbook(load_workbook(book1_twb))
    model = map_model(workbook, MigrationReport()).model
    measures = {m.name: (t.name, m.expression) for t in model.tables for m in t.measures}
    assert measures["Orders (Count)"] == ("Orders", "COUNTROWS('Orders')")
    assert measures["Returns (Count)"] == ("Returns", "COUNTROWS('Returns')")
    kpi = next(v for p in map_visuals(workbook, model, MigrationReport()) for v in p.visuals
               if v.source_sheet == "Key Performance Indicators")
    assert {"Orders (Count)", "Returns (Count)"} <= {f.property for f in kpi.wells["Values"]}


def test_a_row_count_of_a_single_table_source_finds_its_table():
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorkbook
    from t2pbi.mapping.model_mapper import _add_row_count_measures

    # A one-table datasource is named after the datasource, not its logical table.
    model = PBIModel(name="M", tables=[PBITable(name="Sample - Superstore", columns=[PBIColumn(name="Sales", data_type="double", source_column="Sales")])])
    sheet = _sheet(measure_names=[_ref("cnt:Orders_" + "A" * 32 + ":qk")])
    _add_row_count_measures(TableauWorkbook(source_name="W", worksheets=[sheet]), model, MigrationReport())
    assert [(m.name, m.expression) for m in model.tables[0].measures] == [("Orders (Count)", "COUNTROWS('Sample - Superstore')")]


def test_a_row_count_finds_its_single_table_source_among_several():
    # Regression (hospitality, Tableau Public): two datasources, each one table named after the
    # datasource ("Hospitality"), not its logical table ("Hospitality.csv"): the count was dropped.
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import (
        TableauDatasource,
        TableauEncoding,
        TableauRelation,
        TableauWorkbook,
    )
    from t2pbi.mapping.model_mapper import _add_row_count_measures

    def table(name):
        return PBITable(name=name, columns=[PBIColumn(name="x", data_type="string", source_column="x")])

    model = PBIModel(name="M", tables=[table("Property"), table("Hospitality")])
    sources = [TableauDatasource(name="a", caption="Property", relations=[TableauRelation(name="Sheet1")]),
               TableauDatasource(name="b", caption="Hospitality", relations=[TableauRelation(name="Hospitality.csv")])]
    sheet = _sheet(encodings=[TableauEncoding(kind="text", field=_ref("cnt:Hospitality.csv_" + "E" * 32 + ":qk"))])
    _add_row_count_measures(TableauWorkbook(source_name="W", worksheets=[sheet], datasources=sources), model, MigrationReport())
    assert [(m.name, m.expression) for m in model.tables[1].measures] == [
        ("Hospitality.csv (Count)", "COUNTROWS('Hospitality')")]
    assert not model.tables[0].measures


# ------------------------------------------------------------------------------------------------
# Found by the local corpus (samples/local): fields with display names, sheets with no axis.
# ------------------------------------------------------------------------------------------------


def _captioned_workbook(*sheets):
    """A workbook whose columns have captions, as Tableau gives CSV columns ("job_ads" -> "Job Ads")."""

    from t2pbi.ir.tableau_ir import (
        TableauColumn,
        TableauDatasource,
        TableauDataType,
        TableauWorkbook,
    )

    columns = [
        TableauColumn(name="[job_ads]", caption="Job Ads", datatype=TableauDataType.REAL, role=TableauRole.MEASURE),
        TableauColumn(name="[state]", caption="State", datatype=TableauDataType.STRING),
        TableauColumn(name="[sales]", caption="Sales", datatype=TableauDataType.REAL, role=TableauRole.MEASURE),
    ]
    return TableauWorkbook(source_name="W", datasources=[TableauDatasource(name="ds", caption="Jobs", columns=columns)],
                           worksheets=list(sheets))


def test_shelf_fields_resolve_through_their_display_names():
    sheet = _sheet(mark_class="Bar", cols=[_ref("none:state:nk")], rows=[_ref("sum:job_ads:qk")])
    workbook = _captioned_workbook(sheet)
    model = map_model(workbook, MigrationReport()).model
    assert {c.name for t in model.tables for c in t.columns} >= {"Job Ads", "State"}  # the model shows captions
    visual = map_visuals(workbook, model, MigrationReport())[0].visuals[0]
    assert _roles(visual) == {"Category": ["State"], "Y": ["Job Ads"]}  # shelves say job_ads / state


def test_the_translator_is_told_which_model_name_a_formula_field_has():
    from t2pbi.mapping.expression_translator import schema_context

    workbook = _captioned_workbook()
    context = schema_context(map_model(workbook, MigrationReport()).model, workbook.display_names())
    assert "[job_ads] -> [Job Ads]" in context


def test_measures_with_no_dimension_become_a_card():
    from t2pbi.ir.tableau_ir import TableauEncoding

    big_number = _sheet(name="kpi", mark_class="Text", encodings=[TableauEncoding(kind="text", field=_ref("sum:Sales:qk"))])
    shelf_only = _sheet(name="total", mark_class="Automatic", rows=[_ref("sum:Sales:qk")])
    pages, _ = _map(big_number, shelf_only)
    for name in ("kpi", "total"):
        visual = pages[name].visuals[0]
        assert (visual.visual_type, _roles(visual)) == ("cardVisual", {"Data": ["Sales"]})


def test_measures_on_both_shelves_make_a_scatter_plot():
    from t2pbi.ir.tableau_ir import TableauEncoding

    sheet = _sheet(mark_class="Circle", cols=[_ref("sum:Sales:qk")], rows=[_ref("sum:Profit:qk")],
                   encodings=[TableauEncoding(kind="lod", field=_ref("none:Region:nk")),
                              TableauEncoding(kind="color", field=_ref("none:Segment:nk"))])
    visual = _map(sheet)[0]["S"].visuals[0]
    assert visual.visual_type == "scatterChart"
    assert _roles(visual) == {"X": ["Sales"], "Y": ["Profit"], "Category": ["Region"], "Series": ["Segment"]}


def test_a_chart_whose_axis_didnt_migrate_falls_back_instead_of_breaking():
    from t2pbi.ir.tableau_ir import TableauEncoding

    # The axis field is unknown to the model (e.g. a dimension calculation), but a colour split
    # migrated: a column chart without its required Category would be rejected by Power BI.
    sheet = _sheet(name="split", mark_class="Bar", cols=[_ref("none:Nowhere:nk")], rows=[_ref("sum:Sales:qk")],
                   encodings=[TableauEncoding(kind="color", field=_ref("none:Region:nk"))])
    pages, report = _map(sheet)
    visual = pages["split"].visuals[0]
    assert visual.visual_type == "tableEx" and set(_roles(visual)["Values"]) == {"Region", "Sales"}
    assert any("needs Category" in i.message and "shown as 'tableEx'" in i.message for i in report.issues)


def test_each_visual_records_its_tableau_sheet(book1_twb):
    from t2pbi.emit.pbir_writer import SHEET_ANNOTATION

    workbook = parse_workbook(load_workbook(book1_twb))
    pages = map_visuals(workbook, map_model(workbook, MigrationReport()).model, MigrationReport())
    dashboard = next(p for p in pages if p.display_name == "Executive Overview")
    charts = [v for v in dashboard.visuals if v.visual_type != "slicer"]
    assert {v.source_sheet for v in charts} == set(workbook.dashboards[0].worksheet_names)
    annotations = build_visual_json(charts[0])["annotations"]
    assert annotations == [{"name": SHEET_ANNOTATION, "value": charts[0].source_sheet}]


def test_a_pie_mark_becomes_a_pie_chart():
    from t2pbi.ir.tableau_ir import TableauEncoding

    sheet = _sheet(mark_class="Pie", encodings=[TableauEncoding(kind="color", field=_ref("none:Region:nk")),
                                                TableauEncoding(kind="wedge-size", field=_ref("sum:Sales:qk"))])
    visual = _map(sheet)[0]["S"].visuals[0]
    assert (visual.visual_type, _roles(visual)) == ("pieChart", {"Category": ["Region"], "Y": ["Sales"]})


def test_empty_shelves_with_a_size_measure_make_a_treemap():
    from t2pbi.ir.tableau_ir import TableauEncoding

    sheet = _sheet(mark_class="Automatic", encodings=[TableauEncoding(kind="size", field=_ref("sum:Sales:qk")),
                                                      TableauEncoding(kind="text", field=_ref("none:Region:nk")),
                                                      TableauEncoding(kind="text", field=_ref("none:Segment:nk"))])
    visual = _map(sheet)[0]["S"].visuals[0]
    assert visual.visual_type == "treemap"
    assert _roles(visual) == {"Group": ["Region"], "Details": ["Segment"], "Values": ["Sales"]}
