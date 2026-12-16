"""A workbook's data files are found on this machine, as Tableau finds them when a workbook moved:
at the saved path, beside the workbook, or in a ``data`` folder beside it."""

from __future__ import annotations

from pathlib import Path

from t2pbi.graph import MigrationContext, migrate
from t2pbi.ingest.data_files import locate
from t2pbi.ir.tableau_ir import TableauConnection, TableauDatasource, TableauWorkbook
from t2pbi.llm import NoAnswerChat
from t2pbi.mapping.report import IssueSeverity, MigrationReport


def _workbook(*connections: TableauConnection) -> TableauWorkbook:
    return TableauWorkbook(
        source_name="wb",
        datasources=[TableauDatasource(name="ds", caption="Sales", connections=list(connections))],
    )


def _located(workbook: TableauWorkbook, folder: Path, skip=()) -> tuple[list[TableauConnection], MigrationReport]:
    report = MigrationReport()
    result = locate(workbook, folder / "wb.twb", report, skip=skip)
    return result.datasources[0].connections, report


def _file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    return path


def test_a_file_at_its_saved_full_path_is_left_as_it_is(tmp_path):
    saved = _file(tmp_path / "elsewhere" / "orders.csv")
    connection = TableauConnection(cls="textscan", directory=str(saved.parent), filename="orders.csv")

    (located,), report = _located(_workbook(connection), tmp_path / "book")

    assert located == connection and report.issues == []


def test_a_relative_path_is_taken_from_the_workbooks_folder(tmp_path):
    data = _file(tmp_path / "data" / "superstore.xls")

    (located,), report = _located(_workbook(TableauConnection(cls="excel-direct", filename="data/superstore.xls")), tmp_path)

    assert located.file_path == str(data.resolve()) and located.directory is None
    assert report.issues == []  # the path as saved works: nothing to say


def test_a_file_moved_beside_the_workbook_is_found_there(tmp_path):
    beside = _file(tmp_path / "orders.csv")
    connection = TableauConnection(cls="textscan", directory="C:/Users/someone/Desktop", filename="orders.csv")

    (located,), report = _located(_workbook(connection), tmp_path)

    assert located.file_path == str(beside.resolve())
    (info,) = report.issues
    assert info.severity is IssueSeverity.INFO and info.object_name == "Sales"
    assert "beside the workbook" in info.message and "C:/Users/someone/Desktop/orders.csv" in info.message


def test_a_file_in_a_data_folder_beside_the_workbook_is_found_there(tmp_path):
    data = _file(tmp_path / "data" / "superstore.xls")
    connection = TableauConnection(cls="excel-direct", filename=r"D:\exports\superstore.xls")

    (located,), report = _located(_workbook(connection), tmp_path)

    assert located.file_path == str(data.resolve())
    assert "in the workbook's data folder" in report.issues[0].message


def test_a_file_not_found_keeps_its_saved_path_with_a_warning(tmp_path):
    connection = TableauConnection(cls="textscan", directory="/data", filename="orders.csv")

    (located,), report = _located(_workbook(connection), tmp_path)

    assert located == connection
    (warning,) = report.issues
    assert warning.severity is IssueSeverity.WARNING
    assert warning.message.startswith("orders.csv isn't on this machine (saved at /data/orders.csv")
    assert "beside the workbook" in warning.detail


def test_a_source_whose_data_comes_from_elsewhere_is_not_warned_about(tmp_path):
    # Its packaged extract is unpacked instead (--use-packaged-data).
    _, report = _located(_workbook(TableauConnection(cls="textscan", filename="gone.csv")), tmp_path, skip={"ds"})

    assert report.issues == []


def test_only_file_connections_are_looked_for(tmp_path):
    server = TableauConnection(cls="sqlserver", server="db.example", dbname="Sales", filename="ignored.mdf")

    (located,), report = _located(_workbook(server), tmp_path)

    assert located == server and report.issues == []


def test_the_workbook_it_was_given_is_not_changed(tmp_path):
    _file(tmp_path / "orders.csv")
    workbook = _workbook(TableauConnection(cls="textscan", directory="/gone", filename="orders.csv"))

    _located(workbook, tmp_path)

    assert workbook.datasources[0].connections[0].directory == "/gone"


def test_a_saved_path_joins_directory_and_filename():
    assert TableauConnection(cls="textscan", directory="/data", filename="orders.csv").file_path == "/data/orders.csv"
    assert TableauConnection(cls="textscan", directory="C:\\x\\", filename="a.csv").file_path == "C:\\x\\a.csv"
    # A full path in filename stands alone.
    assert TableauConnection(cls="excel-direct", directory="/d", filename="C:/y/b.xls").file_path == "C:/y/b.xls"


def test_book1_loads_the_data_it_carries(book1_twb, tmp_path):
    # The sample a new user runs first: its Excel file is in the repo, found by a relative path.
    result = migrate(book1_twb, tmp_path, MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False))

    data = str((book1_twb.parent / "data" / "sample_-_superstore.xls").resolve())
    tables = (tmp_path / "Book1.SemanticModel" / "definition" / "tables").glob("*.tmdl")
    assert any(f'File.Contents("{data}")' in t.read_text(encoding="utf-8") for t in tables)
    assert not any(i.stage == "ingest" and i.severity is IssueSeverity.WARNING for i in result.report.issues)
