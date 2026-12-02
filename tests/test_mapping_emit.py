"""Tests for mapping and TMDL emission."""

from __future__ import annotations

import pytest

from t2pbi.emit.pbip_assembler import assemble_pbip
from t2pbi.emit.tmdl_writer import render_semantic_model, table_file_name
from t2pbi.fidelity.project import read_project
from t2pbi.ir.powerbi_ir import PBIDataType, PBIMeasure, PBIModel, PBITable, SummarizeBy
from t2pbi.mapping.model_mapper import UNTRANSLATED_DAX
from t2pbi.validate.tmdl_cli import definition_dir, run_tmdl_validation


def test_map_model_structure(superstore_twb, mapped):
    result = mapped(superstore_twb)
    model = result.model

    assert model.name == "superstore"
    assert len(model.tables) == 1

    table = model.tables[0]
    assert table.name == "Superstore"

    sales = next(c for c in table.columns if c.name == "Sales")
    assert sales.data_type is PBIDataType.DOUBLE
    assert sales.summarize_by is SummarizeBy.SUM

    category = next(c for c in table.columns if c.name == "Category")
    assert category.data_type is PBIDataType.STRING
    assert category.summarize_by is SummarizeBy.NONE

    measures = {m.name: m for m in table.measures}
    assert set(measures) == {"Profit Ratio", "Target Margin"}
    # A FIXED LOD has a value per row: a calculated column, translated later.
    per_customer = next(c for c in table.columns if c.name == "Sales per Customer")
    assert per_customer.expression == "BLANK()" and per_customer.description.startswith("TODO")
    # The workbook's parameter, fixed at its saved value.
    assert (measures["Target Margin"].expression, measures["Target Margin"].display_folder) == ("0.15", "Parameters")


def test_pending_expressions_flagged(superstore_twb, mapped):
    result = mapped(superstore_twb)

    assert set(result.pending_expressions) == {
        "Superstore::Profit Ratio",
        "Superstore::Sales per Customer",
    }
    # Untranslated measures keep a valid placeholder body.
    for measure in result.model.tables[0].measures:
        if measure.display_folder != "Parameters":
            assert measure.expression == UNTRANSLATED_DAX


def test_render_tmdl(superstore_twb, mapped):
    model = mapped(superstore_twb).model
    files = render_semantic_model(model)

    assert "database.tmdl" in files
    assert "model.tmdl" in files
    assert "tables/Superstore.tmdl" in files

    # The model must be marked as V3 (enhanced metadata) or Desktop refuses modeling changes.
    assert "defaultPowerBIDataSourceVersion: powerBI_V3" in files["model.tmdl"]

    table_tmdl = files["tables/Superstore.tmdl"]
    assert "table Superstore" in table_tmdl
    assert "column Sales" in table_tmdl
    assert "summarizeBy: sum" in table_tmdl
    # Names with spaces are single-quoted.
    assert "column 'Order Date'" in table_tmdl
    assert "measure 'Profit Ratio' = BLANK()" in table_tmdl
    # Partition uses tab indentation and an M source.
    assert "\tpartition" in table_tmdl


def test_multiline_measure_keeps_its_properties(tmp_path):
    # Regression: a body at the properties' indentation made TOM read `formatString: 0.0` as DAX.
    measure = PBIMeasure(name="Doubled", expression="VAR s = 1\nRETURN\n    s * 2", format_string="0.0")
    model = PBIModel(name="M", tables=[PBITable(name="T", measures=[measure])])
    tmdl = render_semantic_model(model)["tables/T.tmdl"]

    assert "\tmeasure Doubled =\n\t\t\tVAR s = 1\n\t\t\tRETURN\n\t\t\t    s * 2\n\t\tformatString: 0.0" in tmdl
    # Read back the way TOM does: the body ends where the properties start.
    for rel, text in render_semantic_model(model).items():
        path = tmp_path / "M.SemanticModel" / "definition" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert read_project(tmp_path).measures["Doubled"] == ("T", "VAR s = 1 RETURN s * 2")


@pytest.mark.external("tmdl-validate")
def test_a_tableau_group_becomes_a_calculated_column(tmp_path):
    # call_center "Response Time (group)", hr_attrition "Age group": a group isn't a physical
    # column, so it was dropped (metadata) or loaded blank; now computed from the grouped column.
    from t2pbi.ingest import load_workbook
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.parse import parse_workbook

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Calls' name='ds'>"
        "<connection class='textscan' filename='c.csv'><relation name='Calls' table='[Calls]' type='table' />"
        "</connection>"
        "<column datatype='string' name='[Response Time (group)]' role='dimension' type='nominal'>"
        "<calculation class='categorical-bin' column='[response_time]' new-bin='true'>"
        "<bin default-name='false' value='&quot;Met&quot;'><value>&quot;Above SLA&quot;</value>"
        "<value>&quot;Within SLA&quot;</value></bin>"
        "<bin default-name='false' value='&quot;Unmet&quot;'><value>&quot;Below SLA&quot;</value>"
        "<value>%null%</value></bin></calculation></column>"
        "<metadata-records><metadata-record class='column'><remote-name>response_time</remote-name>"
        "<local-name>[response_time]</local-name><parent-name>[Calls]</parent-name>"
        "<local-type>string</local-type></metadata-record></metadata-records>"
        "</datasource></datasources></workbook>",
        encoding="utf-8",
    )
    model = map_model(parse_workbook(load_workbook(twb)), MigrationReport()).model
    group = next(c for c in model.tables[0].columns if c.name == "Response Time (group)")
    assert group.expression == (
        "SWITCH(TRUE(), 'Calls'[response_time] IN {\"Above SLA\", \"Within SLA\"}, \"Met\", "
        "'Calls'[response_time] IN {\"Below SLA\"} || ISBLANK('Calls'[response_time]), \"Unmet\", "
        "'Calls'[response_time])"
    )
    assert "Response Time (group)" not in model.tables[0].partition.m_source  # computed, not loaded

    pbip = assemble_pbip(model, tmp_path / "out")
    result = run_tmdl_validation(definition_dir(pbip))
    assert result is not None and result.get("result") == "succeeded", result
    assert "Response Time (group)" in read_project(tmp_path / "out").columns["Calls"]

    # hr_attrition: "Age group" groups "Age (copy)", a calculation that is just [response_time] here.
    copy = ("<column caption='rt (copy)' datatype='string' name='[Copy_1]' role='dimension' type='nominal'>"
            "<calculation class='tableau' formula='[response_time]' /></column>")
    text = twb.read_text(encoding="utf-8").replace("column='[response_time]'", "column='[Copy_1]'")
    twb.write_text(text.replace("<metadata-records>", copy + "<metadata-records>"), encoding="utf-8")
    model = map_model(parse_workbook(load_workbook(twb)), MigrationReport()).model
    group = next(c for c in model.tables[0].columns if c.name == "Response Time (group)")
    assert group.expression.startswith("SWITCH(TRUE(), 'Calls'[response_time] IN")


@pytest.mark.parametrize(("tableau", "power_bi"), [
    ('c"$"#,##0,K;("$"#,##0,K)', '"$"#,##0,"K";("$"#,##0,"K")'),  # thousands, the K quoted
    ("n#,##0,,.0M;-#,##0,,.0M", '#,##0,,.0"M";-#,##0,,.0"M"'),  # millions
    ("p0.0%", "0.0%"),
    ("*+0.0%;-0.0%;=", '+0.0%;-0.0%;"="'),  # zero shown as "="
    ("*▲0.0%; ▼0.0%;", '"▲"0.0%; "▼"0.0%;'),  # an empty zero section shows nothing, as in Tableau
    ('n"🕑 "#,##0" s"', '"🕑 "#,##0" s"'),
    ("n0.00E+00", "0.00E+00"),
    ("*mmmm yyyy", None),  # a date format: no digits to place
    (None, None),
])
def test_tableau_number_formats_become_power_bi_format_strings(tableau, power_bi):
    from t2pbi.mapping.number_formats import power_bi_format

    assert power_bi_format(tableau) == power_bi


@pytest.mark.external("tmdl-validate")
def test_a_fields_tableau_format_is_its_format_string(tmp_path):
    # superstore_business, spend_analytics: "$3,820", "$1.2M" in Tableau, 3820.12 when migrated.
    from t2pbi.ingest import load_workbook
    from t2pbi.mapping.model_mapper import map_model
    from t2pbi.mapping.report import MigrationReport
    from t2pbi.parse import parse_workbook

    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Orders' name='ds'>"
        "<connection class='textscan' filename='o.csv'><relation name='Orders' table='[Orders]' type='table' />"
        "</connection>"
        "<column datatype='real' default-format='c&quot;$&quot;#,##0;(&quot;$&quot;#,##0)' name='[Sales]' "
        "role='measure' type='quantitative' />"
        "<column datatype='date' default-format='*mmmm yyyy' name='[Day]' role='dimension' type='ordinal' />"
        "<column caption='Margin' datatype='real' default-format='p0.0%' name='[Calculation_1]' role='measure' "
        "type='quantitative'><calculation class='tableau' formula='SUM([Sales]) / 2' /></column>"
        "<metadata-records><metadata-record class='column'><remote-name>Sales</remote-name>"
        "<local-name>[Sales]</local-name><parent-name>[Orders]</parent-name><local-type>real</local-type>"
        "</metadata-record><metadata-record class='column'><remote-name>Day</remote-name>"
        "<local-name>[Day]</local-name><parent-name>[Orders]</parent-name><local-type>date</local-type>"
        "</metadata-record></metadata-records></datasource></datasources></workbook>",
        encoding="utf-8",
    )
    model = map_model(parse_workbook(load_workbook(twb)), MigrationReport()).model
    table = model.tables[0]
    assert {c.name: c.format_string for c in table.columns} == {"Sales": '"$"#,##0;("$"#,##0)', "Day": None}
    assert table.measures[0].format_string == "0.0%"

    tmdl = render_semantic_model(model)["tables/Orders.tmdl"]
    assert 'formatString: """$""#,##0;(""$""#,##0)"' in tmdl  # quoted, its quotes doubled
    pbip = assemble_pbip(model, tmp_path / "out")
    result = run_tmdl_validation(definition_dir(pbip))
    assert result is not None and result.get("result") == "succeeded", result


def test_table_file_names_are_valid_on_windows():
    used: set[str] = set()
    assert table_file_name("Sales Data Extract | Tableau Accelerators", used) == "Sales Data Extract _ Tableau Accelerators"
    assert table_file_name("Sales Data Extract ? Tableau Accelerators", used) == "Sales Data Extract _ Tableau Accelerators (2)"
    assert table_file_name("Orders", used) == "Orders"
    assert table_file_name("orders", used) == "orders (2)"  # Windows file names ignore case
    assert table_file_name("CON", used) == "_CON"
    assert table_file_name("Totals.", used) == "Totals"
    assert table_file_name("Orders", set()) == "Orders"  # nothing to clean: the name as is


@pytest.mark.external("tmdl-validate")
def test_table_named_with_forbidden_file_characters_writes_and_loads(tmp_path):
    # Regression (spend_analytics, a Tableau Public workbook): a table named
    # "Sales Data Extract | Tableau Accelerators" crashed the write, since its file was named after it.
    name = "Sales Data Extract | Tableau Accelerators"
    model = PBIModel(name="M", tables=[PBITable(name=name, measures=[PBIMeasure(name="One", expression="1")])])

    pbip = assemble_pbip(model, tmp_path)

    result = run_tmdl_validation(definition_dir(pbip))
    assert result is not None and result.get("result") == "succeeded", result
    # The table keeps its name: it comes from the `table` line, not the file name.
    assert read_project(tmp_path).measures["One"] == (name, "1")
