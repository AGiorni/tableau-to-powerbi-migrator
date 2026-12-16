"""The Power Query written for Excel files. Power Query reads a legacy ``.xls`` through the Access
engine, which turned dates into text in the machine's format: wrong or blank on a day-first
machine. What each query loads was checked in Power BI Desktop (DEVLOG 2026-12-16); these pin the
queries themselves."""

from __future__ import annotations

import pytest

from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType
from t2pbi.ir.tableau_ir import TableauConnection, TableauRelation
from t2pbi.mapping.powerquery import build_m_source


def _column(name: str, data_type: PBIDataType) -> PBIColumn:
    return PBIColumn(name=name, data_type=data_type, source_column=name)


DATE = _column("Order Date", PBIDataType.DATE_TIME)
ZIP = _column("Zip", PBIDataType.STRING)
PRICE = _column("Avg. Price", PBIDataType.DOUBLE)


def _query(filename: str, columns: list[PBIColumn]) -> str:
    connection = TableauConnection(cls="excel-direct", filename=filename)
    m, warning = build_m_source(connection, TableauRelation(name="Orders", table="[Orders$]"), columns)
    assert warning is None
    return m


@pytest.mark.parametrize("filename", ["C:/d/book.xls", "C:/d/BOOK.XLS", "C:/d/book.xlsb"])
def test_a_legacy_file_takes_texts_from_one_read_and_values_from_the_other(filename):
    m = _query(filename, [DATE, ZIP, PRICE])

    assert f'Excel.Workbook(File.Contents("{filename}"), null, true)' in m
    assert f'Excel.Workbook(File.Contents("{filename}"), true, true)' in m
    assert 'TextColumns = {"Zip"}' in m
    assert 'ValueColumns = {"Order Date", "Avg. Price"}' in m
    # The read with headers renames "Avg. Price" to "Avg# Price": names come from the other one.
    assert "Table.ColumnNames(AsText)" in m
    assert "Typed = Table.TransformColumnTypes(Combined, " in m
    assert m.endswith("in\n    Typed")


@pytest.mark.parametrize("columns", [[ZIP], []])
def test_a_legacy_file_without_values_gets_the_usual_query(columns):
    assert _query("C:/d/book.xls", columns) == _query("C:/d/book.xlsx", columns).replace(".xlsx", ".xls")


def test_a_legacy_file_without_texts_keeps_the_names_of_the_text_read():
    m = _query("C:/d/book.xls", [DATE])
    assert "Combined" not in m
    assert "Table.TransformColumnTypes(AsValues, " in m


def test_a_modern_file_is_read_once_and_its_headers_promoted():
    # Microsoft advises against Excel.Workbook's header argument here, and its dates are fine.
    m = _query("C:/d/book.xlsx", [DATE, ZIP])
    assert m.count("Excel.Workbook") == 1
    assert 'Source = Excel.Workbook(File.Contents("C:/d/book.xlsx"), null, true)' in m
    assert "Headers = Table.PromoteHeaders(Navigation, [PromoteAllScalars=true])" in m


def test_names_are_escaped_in_the_column_lists():
    m = _query("C:/d/book.xls", [DATE, _column('Size 5"', PBIDataType.STRING)])
    assert 'TextColumns = {"Size 5"""}' in m
