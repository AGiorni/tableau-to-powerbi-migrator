"""Tests for the offline DAX check.

The translate/repair loop that uses these validators is tested in test_graph.py.
"""

from __future__ import annotations

from t2pbi.ir.powerbi_ir import (
    PBIColumn,
    PBIDataType,
    PBIMeasure,
    PBIModel,
    PBITable,
)
from t2pbi.validate import validate_dax


def _model_with(*, columns, measures=(), relationships=()):
    table = PBITable(
        name="Sales",
        columns=[PBIColumn(name=c, data_type=PBIDataType.DOUBLE, source_column=c) for c in columns],
        measures=list(measures),
    )
    return PBIModel(name="m", tables=[table], relationships=list(relationships))


# --- DAX validation --------------------------------------------------------------------------


def test_dax_balanced_delimiters_ok():
    model = _model_with(columns=["Sales"])
    assert validate_dax("SUM('Sales'[Sales])", model) == []


def test_dax_unbalanced_paren_is_delimiter_issue():
    model = _model_with(columns=["Sales"])
    issues = validate_dax("SUM('Sales'[Sales]", model)
    assert any(i.kind == "delimiter" for i in issues)


def test_dax_unknown_reference_is_only_a_warning_kind():
    model = _model_with(columns=["Sales"])
    issues = validate_dax("SUM('Sales'[Profit])", model)
    assert [i.kind for i in issues] == ["reference"]


def test_dax_known_measure_reference_ok():
    model = _model_with(
        columns=["Sales"],
        measures=[PBIMeasure(name="Total", expression="SUM('Sales'[Sales])")],
    )
    assert validate_dax("[Total] * 2", model) == []


# --- The mapped model --------------------------------------------------------------------------


def test_real_sql_sample_model_has_its_join_key(sales_sql_twb, mapped):
    # The mapper adds the hidden join-key column the relationship needs.
    model = mapped(sales_sql_twb).model
    columns = {t.name: {c.name for c in t.columns} for t in model.tables}
    for rel in model.relationships:
        assert rel.from_column in columns[rel.from_table] and rel.to_column in columns[rel.to_table]

    customers = next(t for t in model.tables if t.name == "Customers")
    key = next(c for c in customers.columns if c.name == "CustomerID")
    assert key.is_hidden is True

