"""The agent's model edits: one measure or calculated column at a time, in place, nothing else."""

from __future__ import annotations

import pytest

from t2pbi.refine.model_files import (
    ModelFileError,
    ModelFiles,
    model_fingerprint,
    object_expression,
)

ORDERS = """table Orders

\tcolumn 'Order Date'
\t\tdataType: dateTime
\t\tsummarizeBy: none
\t\tsourceColumn: "Order Date"

\tcolumn Profit
\t\tdataType: double
\t\tsummarizeBy: sum
\t\tsourceColumn: Profit

\t/// Tableau: [Profit] > 0, per order
\tmeasure 'Order Profitable?' = CALCULATE(SUM('Orders'[Profit]), ALLEXCEPT('Orders', 'Orders'[Order ID])) > 0

\tmeasure 'Profit per order' =
\t\t\tDIVIDE(
\t\t\t\tSUM('Orders'[Profit]),
\t\t\t\tCOUNT('Orders'[Order ID]))
\t\tformatString: 0.00

\tpartition Orders-partition = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t\tSource = 1
\t\t\tin
\t\t\t\tSource

"""

RETURNS = """table 'Returns | 2024'

\tcolumn Returned
\t\tdataType: string
\t\tsummarizeBy: none
\t\tsourceColumn: Returned

\tmeasure 'Return Count' = COUNTROWS('Returns | 2024')

"""


@pytest.fixture
def model(tmp_path):
    tables = tmp_path / "Book.SemanticModel" / "definition" / "tables"
    tables.mkdir(parents=True)
    (tables / "Orders.tmdl").write_text(ORDERS, encoding="utf-8", newline="")
    (tables / "Returns _ 2024.tmdl").write_text(RETURNS, encoding="utf-8", newline="")  # a cleaned file name
    return ModelFiles(tmp_path)


def _orders(model: ModelFiles) -> str:
    return (model.tables_dir / "Orders.tmdl").read_text(encoding="utf-8")


def test_tables_and_objects_are_read_from_the_files(model):
    assert model.tables() == ["Orders", "Returns | 2024"]  # the declared name, not the file's
    assert model.objects("Orders") == [
        {"kind": "column", "name": "Order Date", "calculated": False},
        {"kind": "column", "name": "Profit", "calculated": False},
        {"kind": "measure", "name": "Order Profitable?", "calculated": True},
        {"kind": "measure", "name": "Profit per order", "calculated": True},
    ]
    text = model.read_object("Orders", "Order Profitable?")
    assert text.startswith("/// Tableau: [Profit] > 0, per order\nmeasure 'Order Profitable?' = CALCULATE(")
    multi = model.read_object("Orders", "Profit per order")
    assert multi.endswith("\tformatString: 0.00")
    assert object_expression("\t" + multi.replace("\n", "\n\t")) == (
        "DIVIDE(\n\tSUM('Orders'[Profit]),\n\tCOUNT('Orders'[Order ID]))"
    )


def test_a_new_calculated_column_goes_before_the_partition(model):
    message = model.write_object("Orders", (
        "column 'Order Month' = DATE(YEAR('Orders'[Order Date]), MONTH('Orders'[Order Date]), 1)\n"
        "\tdataType: dateTime\n\tsummarizeBy: none\n"
    ))
    assert message == "added column 'Order Month' on table 'Orders'"
    text = _orders(model)
    assert "\t\tformatString: 0.00\n\n\tcolumn 'Order Month' = DATE(" in text
    assert "\t\tsummarizeBy: none\n\n\tpartition Orders-partition = m" in text
    assert {"kind": "column", "name": "Order Month", "calculated": True} in model.objects("Orders")


def test_a_dimension_calculation_measure_becomes_a_column_in_place(model):
    before = _orders(model)
    message = model.write_object("Orders", (
        "    column 'Order Profitable?' = CALCULATE(SUM('Orders'[Profit]), ALLEXCEPT('Orders', 'Orders'[Order ID])) > 0\n"
        "    \tdataType: boolean\n    \tsummarizeBy: none"
    ))
    assert message == "replaced measure 'Order Profitable?' with a column on table 'Orders'"
    after = _orders(model)
    assert "/// Tableau" not in after  # the old object, its description included, is gone
    assert "\tcolumn 'Order Profitable?' = CALCULATE(" in after and "\t\tdataType: boolean" in after
    # Only that object's lines changed; everything around it is as it was.
    assert after.split("\tcolumn 'Order Profitable?'")[0] == before.split("\t/// Tableau")[0]
    assert after.endswith(before[before.index("\tmeasure 'Profit per order'"):])


def test_delete_removes_the_object_and_its_separator(model):
    assert model.delete_object("Orders", "Profit per order") == "deleted measure 'Profit per order' from table 'Orders'"
    assert "Profit per order" not in _orders(model)
    assert "> 0\n\n\tpartition Orders-partition" in _orders(model)


@pytest.mark.parametrize(("table", "tmdl", "why"), [
    ("Orders", "column Profit = 1\n\tdataType: int64", "is a data column"),
    ("Orders", "column 'New'\n\tdataType: string\n\tsourceColumn: New", "data column (it comes from the source)"),
    ("Orders", "partition p = m\n\tmode: import", "only measures and calculated columns"),
    ("Orders", "measure 'Return Count' = 1", "already on table 'Returns | 2024'"),
    ("Orders", "measure A = 1\nmeasure B = 2", "write exactly one object"),
    ("Orders", "measure A = 1\nformatString: 0", "write exactly one object"),  # property not indented
    ("Orders", "measure A =", "has no expression"),
    ("Sales", "measure A = 1", "no table 'Sales'"),
])
def test_refused_writes_leave_the_files_unchanged(model, table, tmdl, why):
    before = _orders(model)
    with pytest.raises(ModelFileError, match=why.replace("(", r"\(").replace(")", r"\)").replace("|", r"\|")):
        model.write_object(table, tmdl)
    assert _orders(model) == before


def test_data_columns_cant_be_deleted(model):
    with pytest.raises(ModelFileError, match="data column"):
        model.delete_object("Orders", "Profit")


def test_the_fingerprint_follows_the_model_files(model, tmp_path):
    before = model_fingerprint(tmp_path)
    assert model_fingerprint(tmp_path) == before
    model.write_object("Returns | 2024", "measure 'Returned rows' = COUNTROWS('Returns | 2024')")
    assert model_fingerprint(tmp_path) != before
