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
