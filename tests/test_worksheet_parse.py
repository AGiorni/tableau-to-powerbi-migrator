"""Tests for worksheet parsing: mark type, shelves, encodings, field references."""

from __future__ import annotations

import pytest

from t2pbi.ingest import load_workbook
from t2pbi.ir.tableau_ir import TableauRole
from t2pbi.parse import parse_workbook
from t2pbi.parse.tableau_parser import _parse_field_ref, _parse_shelf


def test_field_ref_parsing():
    ref = _parse_field_ref("[federated.abc].[sum:Sales:qk]")
    assert ref is not None
    assert ref.field == "Sales"
    assert ref.aggregation == "sum"
    assert ref.role is TableauRole.MEASURE

    dim = _parse_field_ref("[ds].[none:Category:nk]")
    assert dim is not None
    assert dim.field == "Category"
    assert dim.role is TableauRole.DIMENSION


def test_field_ref_skips_generated_and_internal():
    assert _parse_field_ref("[ds].[Latitude (generated)]") is None
    assert _parse_field_ref("[ds].[:Measure Names]") is None
    assert _parse_field_ref("[ds].[Multiple Values]") is None
    assert _parse_field_ref(None) is None


def test_shelf_splits_nested_fields():
    refs = _parse_shelf("([ds].[none:Category:nk] * [ds].[sum:Sales:qk])")
    assert [(r.field, r.aggregation) for r in refs] == [("Category", "none"), ("Sales", "sum")]


def test_worksheet_parse_book1_if_present(tmp_path):
    from pathlib import Path

    book1 = Path(__file__).resolve().parents[1] / "samples" / "Book1" / "Book1.twb"
    if not book1.exists():
        return  # sample optional

    wb = parse_workbook(load_workbook(book1))
    sheet = next(w for w in wb.worksheets if w.name == "Sales by Category")

    assert sheet.mark_class == "Area"
    row_fields = {(r.field, r.role) for r in sheet.rows}
    assert ("Category", TableauRole.DIMENSION) in row_fields
    assert ("Sales", TableauRole.MEASURE) in row_fields
    assert any(e.kind == "color" for e in sheet.encodings)
    assert any(e.kind == "tooltip" for e in sheet.encodings)


def test_calculations_typed_on_a_shelf_are_parsed_and_mapped(tmp_path):
    # Regression (hr_attrition, web_traffic, call_center: Tableau Public): a calculation typed
    # straight onto a shelf is declared only in its sheet's <datasource-dependencies>. Unparsed,
    # its sheet had "no mappable fields" and was dropped: here a KPI card.
    from t2pbi.ir.powerbi_ir import FieldKind
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    def sheet(name, calc_id, caption, mark="Text"):
        return (
            f"<worksheet name='{name}'><table><view>"
            "<datasources><datasource name='ds' /></datasources>"
            "<datasource-dependencies datasource='ds'>"
            f"<column caption='{caption}' datatype='real' name='[{calc_id}]' role='measure' type='quantitative' "
            f"user:unnamed='{name}'><calculation class='tableau' formula='SUM([Sales])*100' /></column>"
            "</datasource-dependencies></view>"
            f"<panes><pane><mark class='{mark}' /><encodings><text column='[ds].[usr:{calc_id}:qk]' /></encodings>"
            "</pane></panes><rows /><cols /></table></worksheet>"
        )

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><datasources>"
        "<datasource caption='Sales' name='ds'><connection class='textscan' filename='s.csv' />"
        "<column datatype='real' name='[Sales]' role='measure' type='quantitative' /></datasource>"
        "</datasources><worksheets>"
        + sheet("KPI 1", "Calculation_1", "SUM([Sales])*100")
        + sheet("Zero A", "Calculation_2", "0")
        + sheet("Zero B", "Calculation_3", "0")  # same caption, another calculation
        + sheet("Zero A again", "Calculation_2", "0")  # the same calculation on a second sheet
        + sheet("Zero B", "Calculation_4", "0")  # a second "0" made on that same sheet
        + "</worksheets></workbook>",
        encoding="utf-8",
    )

    workbook = parse_workbook(load_workbook(twb))
    calcs = {c.name: c.display_name for c in workbook.datasources[0].calculated_fields}
    assert calcs == {"[Calculation_1]": "SUM([Sales])*100", "[Calculation_2]": "0",
                     "[Calculation_3]": "0 (Zero B)", "[Calculation_4]": "0 (Zero B) 2"}  # measures: unique

    model = map_model(workbook, MigrationReport()).model
    report = MigrationReport()
    pages = map_visuals(workbook, model, report)
    kpi = next(p for p in pages if p.display_name == "KPI 1").visuals[0]
    assert kpi.visual_type == "cardVisual"
    assert [(f.property, f.kind) for f in kpi.wells["Data"]] == [("SUM([Sales])*100", FieldKind.MEASURE)]
    assert not [i for i in report.issues if "no mappable fields" in i.message]


def test_zone_type_written_as_type_attribute(tmp_path):
    # sales_pipeline: filter cards and legends carry ``type=`` instead of ``type-v2=``; they are
    # not copies of the worksheet they name.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type='layout-basic' x='0' y='0' w='100' h='100'>"
        "<zone id='2' name='Pipeline' x='0' y='10' w='100' h='90' />"
        "<zone id='3' name='Pipeline' type='filter' param='[ds].[none:Region:nk]' x='0' y='0' w='50' h='10' />"
        "<zone id='4' name='Pipeline' type='color' x='50' y='0' w='50' h='10' />"
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    dashboard = parse_workbook(load_workbook(twb)).dashboards[0]
    assert [(z.kind, z.worksheet) for z in dashboard.zones] == [("worksheet", "Pipeline"), ("filter", "Pipeline")]
    assert dashboard.zones[1].field.field == "Region"


def test_zones_the_author_hid_are_kept_hidden(tmp_path):
    # hospitality "Overview": a hidden "#checkin by weekday" zone over the shown "trend checkin" one.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><dashboards><dashboard name='D'><zones>"
        "<zone id='1' type-v2='layout-basic' x='0' y='0' w='100' h='100'>"
        "<zone id='2' name='trend' x='0' y='0' w='50' h='50' />"
        "<zone id='3' name='weekday' hidden-by-user='true' x='0' y='0' w='50' h='50' />"
        "<zone id='4' type-v2='layout-flow' hidden-by-user='true' x='50' y='0' w='50' h='50'>"
        "<zone id='5' name='inside' x='50' y='0' w='50' h='50' /></zone>"
        "<zone id='6' name='weekday' type-v2='color' x='90' y='0' w='10' h='10' />"  # its legend
        "</zone></zones></dashboard></dashboards></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    dashboard = workbook.dashboards[0]
    assert [(z.worksheet, z.hidden) for z in dashboard.zones if z.kind == "worksheet"] == [
        ("trend", False), ("weekday", True), ("inside", True)]  # the legend zone isn't a sheet
    assert dashboard.worksheet_names == ["trend", "weekday", "inside"]

    # On the Power BI page: every visual is there (a show/hide button can bring one back), the
    # hidden ones written hidden so they don't cover the one shown.
    from t2pbi.emit.pbir_writer import build_visual_json
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBITable
    from t2pbi.ir.tableau_ir import TableauWorksheet
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.mapping.visual_mapper import map_visuals

    sheets = [TableauWorksheet(name=n, mark_class="Text", rows=[_parse_field_ref("[ds].[none:Region:nk]")])
              for n in ("trend", "weekday", "inside")]
    workbook = workbook.model_copy(update={"worksheets": sheets})
    model = PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region")])])
    page = next(p for p in map_visuals(workbook, model, MigrationReport()) if p.display_name == "D")
    hidden = {v.source_sheet: build_visual_json(v).get("isHidden", False) for v in page.visuals}
    assert hidden == {"trend": False, "weekday": True, "inside": True}


def test_calculations_of_two_datasources_get_distinct_names(tmp_path):
    # account_management: two datasources each with a calculation captioned "1" -> one measure name.
    twb = tmp_path / "x.twb"
    calc = ("<column caption='1' datatype='integer' name='[{id}]' role='measure' type='quantitative'>"
            "<calculation class='tableau' formula='1' /></column>")
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        f"<datasource caption='Info' name='a'>{calc.format(id='Calculation_1')}</datasource>"
        f"<datasource caption='Brown' name='b'>{calc.format(id='Calculation_2')}</datasource>"
        "</datasources></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    names = [c.display_name for ds in workbook.datasources for c in ds.calculated_fields]
    assert names == ["1", "1 (Brown)"]
    assert workbook.display_names()["Calculation_2"] == "1 (Brown)"


def test_a_calculation_named_like_a_column_of_its_datasource_is_renamed(tmp_path):
    # account_management: calculation "Ela?" beside the column "Ela?": Desktop won't open the model.
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Teal' name='a'>"
        "<column datatype='string' name='[Ela?]' role='dimension' type='nominal' />"
        "<column caption='Ela?' datatype='string' name='[Calculation_1]' role='dimension' type='nominal'>"
        "<calculation class='tableau' formula='[Ela?]' /></column></datasource></datasources></workbook>",
        encoding="utf-8",
    )
    calc = parse_workbook(load_workbook(twb)).datasources[0].calculated_fields[0]
    assert calc.display_name == "Ela? (Teal)"


@pytest.mark.parametrize(
    ("ref", "field", "aggregation", "role", "table_calc"),
    [
        ("[ds].[sum:Sales:qk]", "Sales", "sum", "measure", None),
        ("[ds].[none:Region:nk]", "Region", "none", "dimension", None),
        # An instance number: the same field placed twice (e.g. with different table calcs).
        ("[ds].[usr:Calculation_1059753339666751488:qk:7]", "Calculation_1059753339666751488", "usr", "measure", None),
        # A quick table calculation on top of the aggregation.
        ("[ds].[pcto:sum:Sales:qk]", "Sales", "sum", "measure", "pcto"),
        ("[ds].[pcdf:avg:Order Transit Time:qk:1]", "Order Transit Time", "avg", "measure", "pcdf"),
        # A visual-total variant after the field.
        ("[ds].[sum:EmployeeCount:vtmin:qk]", "EmployeeCount", "sum", "measure", None),
        # A running total, stacked under another quick calculation (sales_growth).
        ("[ds].[cum:sum:Item Amplified Booking:qk:2]", "Item Amplified Booking", "sum", "measure", "cum"),
        ("[ds].[pcdf:cum:sum:Item Amplified Booking:qk]", "Item Amplified Booking", "sum", "measure", "pcdf"),
        # A forecast value and its prediction interval (sales_forecast, superstore_analysis).
        ("[ds].[fVal:sum:Calculation_1327154559989264385:qk]", "Calculation_1327154559989264385", "sum", "measure", "fVal"),
        ("[ds].[fPIU:sum:Profit:qk]", "Profit", "sum", "measure", "fPIU"),
        # A field whose own name has a colon (Google Analytics) keeps it.
        ("[ds].[none:ga:channelGrouping:nk]", "ga:channelGrouping", "none", "dimension", None),
        ("[ds].[tmn:ga:date:qk]", "ga:date", "tmn", "measure", None),
    ],
)
def test_column_instance_forms(ref, field, aggregation, role, table_calc):
    from t2pbi.parse.tableau_parser import _parse_field_ref

    parsed = _parse_field_ref(ref)
    assert (parsed.field, parsed.aggregation, parsed.role.value, parsed.table_calc) == (field, aggregation, role, table_calc)
