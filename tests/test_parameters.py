"""Tableau parameters become measures fixed at their saved value."""

from __future__ import annotations

import pytest

from t2pbi.fidelity.derived import field_spec
from t2pbi.fidelity.expectations import FieldSpec
from t2pbi.ingest import load_workbook
from t2pbi.ir.powerbi_ir import PBIDataType
from t2pbi.ir.tableau_ir import TableauFieldRef
from t2pbi.mapping.expression_translator import schema_context
from t2pbi.mapping.model_mapper import PARAMETERS_FOLDER, _dax_literal, map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook


def _param(caption: str, datatype: str, value: str, name: str) -> str:
    return (f"<column caption='{caption}' datatype='{datatype}' name='[{name}]' role='measure' "
            f"type='quantitative' value='{value}'><calculation class='tableau' formula='{value}' /></column>")


def _workbook(tmp_path):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        "<datasource name='Parameters'>"
        + _param("Current Year", "integer", "2018", "LinPack_1")
        + _param("Scope", "string", "&quot;CM_vs_PM&quot;", "Parameter 2")
        + _param("Selected Week", "date", "#2024-12-29#", "Parameter 3")
        + _param("Region", "string", "&quot;East&quot;", "Parameter 4")
        + "</datasource>"
        "<datasource caption='Orders' name='o'>"
        "<column datatype='string' name='[Region]' role='dimension' type='nominal' />"
        "<column datatype='integer' name='[Year]' role='dimension' type='ordinal' />"
        "<column caption='This Year' datatype='boolean' name='[Calculation_1]' role='dimension' type='nominal'>"
        "<calculation class='tableau' formula='[Year] = [Parameters].[LinPack_1]' /></column>"
        "</datasource></datasources></workbook>",
        encoding="utf-8",
    )
    return parse_workbook(load_workbook(twb))


def test_parameters_become_measures_with_their_saved_value(tmp_path):
    workbook = _workbook(tmp_path)
    model = map_model(workbook, MigrationReport()).model

    params = {m.name: m.expression for t in model.tables for m in t.measures if m.display_folder == PARAMETERS_FOLDER}
    # "Region" is also a column: Desktop refuses a measure named like one, so it is suffixed.
    assert params == {
        "Current Year": "2018",
        "Scope": '"CM_vs_PM"',
        "Selected Week": "DATE(2024, 12, 29)",
        "Region (Parameter)": '"East"',
    }
    # Formulas reference the parameter by internal name; the LLM is told what it became.
    assert workbook.display_names()["LinPack_1"] == "Current Year"
    schema = schema_context(model, workbook.display_names())
    assert "[Current Year], [Scope], [Selected Week], [Region (Parameter)]" in schema
    assert "[LinPack_1] -> [Current Year]" in schema


def test_parameter_named_with_its_datasource_prefix(superstore_twb):
    # Some workbooks name the column "[Parameters].[Target Margin]", as formulas reference it.
    workbook = parse_workbook(load_workbook(superstore_twb))
    assert workbook.parameters[0].name == "[Target Margin]"


def test_a_parameter_on_a_shelf_is_expected_as_its_measure():
    # superstore_business: "Selected Week" ([Parameter 4]) on a tooltip shelf, raw "Parameter 4".
    ref = TableauFieldRef(field="Parameter 4", raw="Parameter 4")
    names = {"Parameter 4": "Selected Week"}
    assert field_spec(ref, {}, names, frozenset({"Parameter 4"})) == FieldSpec("Selected Week", "measure")
    assert field_spec(ref, {}, names) == FieldSpec("Selected Week")


@pytest.mark.parametrize(
    ("value", "data_type", "expected"),
    [
        ("0.10000000000000001", PBIDataType.DOUBLE, "0.10000000000000001"),
        ("-3", PBIDataType.INT64, "-3"),
        ("false", PBIDataType.BOOLEAN, "FALSE()"),
        ('"say ""hi"""', PBIDataType.STRING, '"say ""hi"""'),
        ("#2016-01-01#", PBIDataType.DATE_TIME, "DATE(2016, 1, 1)"),
        ("#2016-01-01 13:05:00#", PBIDataType.DATE_TIME, "DATE(2016, 1, 1) + TIME(13, 5, 0)"),
        ("", PBIDataType.INT64, None),
        ("tomorrow", PBIDataType.DATE_TIME, None),
    ],
)
def test_dax_literal(value, data_type, expected):
    assert _dax_literal(value, data_type) == expected
