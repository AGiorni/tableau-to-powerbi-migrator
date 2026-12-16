"""Find a workbook's data files on this machine, as Tableau does when a workbook has moved.

A file connection (a CSV through ``textscan``, an Excel workbook through ``excel-direct``) names
its file by the path it had where the workbook was saved. Tableau, opening a workbook whose file
isn't at that path, looks for it relative to the workbook. Power Query has no such fallback:
``File.Contents`` needs a path that exists where the report is refreshed. So before mapping, each
file connection is resolved once, in this order:

1. the saved path, if the file is there (a relative path is taken from the workbook's folder);
2. a file of the same name beside the workbook;
3. one in a ``data`` folder beside it.

A file found by a relative path or a fallback gets its absolute path; one found at its saved
absolute path is left as it is. One not found keeps its saved path, with a warning: the project
still opens, without that table's rows.
"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path, PureWindowsPath

from t2pbi.ir.tableau_ir import TableauWorkbook
from t2pbi.mapping.report import IssueSeverity, MigrationReport

# The connection classes the model reads from a file (see mapping/powerquery.py).
FILE_CLASSES = frozenset({"textscan", "excel-direct"})


def locate(
    workbook: TableauWorkbook,
    workbook_path: str | Path,
    report: MigrationReport,
    skip: Collection[str] = (),
) -> TableauWorkbook:
    """A copy of ``workbook`` whose file connections name files that exist here, where they can
    be found. ``skip`` names datasources whose data comes from elsewhere (a packaged extract to
    be unpacked): they are still resolved, but not warned about."""

    folder = Path(workbook_path).resolve().parent
    datasources = []
    for ds in workbook.datasources:
        connections = []
        for connection in ds.connections:
            if connection.cls not in FILE_CLASSES or not connection.filename:
                connections.append(connection)
                continue
            saved = connection.file_path
            name = PureWindowsPath(saved).name  # splits on / and \ alike
            found, where = _find(saved, name, folder)
            if found is None:
                if ds.name not in skip:
                    report.add(
                        IssueSeverity.WARNING, "ingest", ds.display_name,
                        f"{name} isn't on this machine (saved at {saved}, nor beside the workbook): "
                        "Power BI Desktop can't load its tables here.",
                        detail=f"Put {name} beside the workbook, or in a 'data' folder beside it, and "
                        "migrate again.",
                    )
                connections.append(connection)
                continue
            if where != "saved":
                report.add(
                    IssueSeverity.INFO, "ingest", ds.display_name,
                    f"Found {name} {where}, at {found}; the workbook saved it at {saved}.",
                )
            if where == "saved" and Path(saved).is_absolute():
                connections.append(connection)  # already a path Power Query can use
            else:
                connections.append(connection.model_copy(update={"filename": str(found), "directory": None}))
        datasources.append(ds.model_copy(update={"connections": connections}))
    return workbook.model_copy(update={"datasources": datasources})


def _find(saved: str, name: str, folder: Path) -> tuple[Path | None, str]:
    """Where the file is (absolute), and which rule found it: 'saved', 'beside the workbook' or
    "in the workbook's data folder"."""

    candidates = [
        (folder / saved, "saved"),  # an absolute saved path ignores folder
        (folder / name, "beside the workbook"),
        (folder / "data" / name, "in the workbook's data folder"),
    ]
    for path, where in candidates:
        if name and path.is_file():
            return path.resolve(), where
    return None, ""
