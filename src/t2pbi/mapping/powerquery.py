"""Generate Power Query (M) source expressions from Tableau connections.

Each Tableau connection class maps to a different M data-access function. This module produces
the ``source = ...`` body for a table partition. Unsupported classes fall back to an empty-table
stub and signal a warning so the migration report can flag them.
"""

from __future__ import annotations

from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType
from t2pbi.ir.tableau_ir import TableauConnection, TableauRelation, strip_brackets

_EMPTY_TABLE = "let\n    Source = #table({}, {})\nin\n    Source"

# Model data type -> M ascription used in Table.TransformColumnTypes.
_M_TYPES: dict[PBIDataType, str] = {
    PBIDataType.INT64: "Int64.Type",
    PBIDataType.DOUBLE: "type number",
    PBIDataType.DECIMAL: "type number",
    PBIDataType.STRING: "type text",
    PBIDataType.BOOLEAN: "type logical",
    PBIDataType.DATE_TIME: "type datetime",
}

# Excel files Power Query reads through the Access engine (ACE) instead of its own reader.
_LEGACY_EXCEL = (".xls", ".xlsb")


def build_m_source(
    connection: TableauConnection | None,
    relation: TableauRelation,
    columns: list[PBIColumn] | None = None,
) -> tuple[str, str | None]:
    """Return ``(m_source, warning)`` for a relation. ``warning`` is None when fully mapped."""

    columns = columns or []
    if connection is None:
        return _EMPTY_TABLE, "No connection resolved; emitted an empty-table stub."

    cls = connection.cls
    if cls == "textscan":
        return _csv(connection, columns), None
    if cls == "excel-direct":
        return _excel(connection, relation, columns), None
    if cls == "sqlserver":
        return _db("Sql.Database", connection, relation, default_schema=None), None
    if cls == "postgres":
        return _db("PostgreSQL.Database", connection, relation, default_schema="public"), None
    if cls == "mysql":
        return _db("MySQL.Database", connection, relation, default_schema=connection.dbname), None

    return (
        _EMPTY_TABLE,
        f"Connection class '{cls}' not yet supported; emitted an empty-table stub.",
    )


def _csv(connection: TableauConnection, columns: list[PBIColumn]) -> str:
    path = connection.file_path
    steps = [
        (
            f'Source = Csv.Document(File.Contents("{_esc(path)}"), '
            '[Delimiter=",", Encoding=65001, QuoteStyle=QuoteStyle.Csv])'
        ),
        "Headers = Table.PromoteHeaders(Source, [PromoteAllScalars=true])",
    ]
    logicals = [c for c in columns if c.data_type is PBIDataType.BOOLEAN]
    if not logicals:
        return _finish(steps, "Headers", columns)
    # A boolean in a CSV is text, and not always "true"/"false": Tableau's Hyper writes an extract's
    # booleans as t/f, which "type logical" turns into errors and the model loads as blanks
    # (sales_summary: Closed blank on every row, so a Closed = true filter emptied the dashboard).
    pairs = ", ".join(
        f'{{"{_esc(c.source_column)}", each if _ = null or Text.Trim(_) = "" then null else '
        f'List.Contains({{"t", "true", "1", "yes", "y"}}, Text.Lower(Text.Trim(_))), type logical}}'
        for c in logicals
    )
    steps.append(f"Logicals = Table.TransformColumns(Headers, {{{pairs}}})")
    return _finish(steps, "Logicals", [c for c in columns if c.data_type is not PBIDataType.BOOLEAN])


def csv_file_source(
    path: str, columns: list[PBIColumn], absent: list[PBIColumn] | None = None, distinct: bool = False
) -> str:
    """A query reading a CSV file t2pbi wrote (an unpacked extract). ``absent`` columns aren't in
    the file: they're added empty, so the model's columns all exist when the table loads.
    ``distinct`` keeps only ``columns``, each combination once (a table read from a file that
    holds other tables' columns too)."""

    connection = TableauConnection(cls="textscan", filename=path)
    query = _csv(connection, columns)
    if not absent and not distinct:
        return query
    body, last = query.rsplit("\nin\n    ", 1)
    steps = [body]
    if distinct and columns:
        names = ", ".join(f'"{_esc(c.source_column)}"' for c in columns)
        steps.append(f"Selected = Table.SelectColumns({last}, {{{names}}})")
        steps.append("Distinct = Table.Distinct(Selected)")
        last = "Distinct"
    for column in absent or []:
        steps.append(
            f'Added{len(steps)} = Table.AddColumn({last}, "{_esc(column.source_column)}", each null, '
            f'{_M_TYPES.get(column.data_type, "type any")})'
        )
        last = f"Added{len(steps) - 1}"
    return ",\n    ".join(steps) + f"\nin\n    {last}"


def _excel(connection: TableauConnection, relation: TableauRelation, columns: list[PBIColumn]) -> str:
    path = connection.file_path
    has_values = any(c.data_type is not PBIDataType.STRING for c in columns)
    if has_values and path.lower().endswith(_LEGACY_EXCEL):
        return _legacy_excel(path, relation.name, columns)
    steps = [
        f"Source = {_excel_workbook(path, headers=False)}",
        f"Navigation = {_excel_item('Source', relation.name)}",
        "Headers = Table.PromoteHeaders(Navigation, [PromoteAllScalars=true])",
    ]
    return _finish(steps, "Headers", columns)


def _legacy_excel(path: str, name: str, columns: list[PBIColumn]) -> str:
    """An ``.xls`` sheet, read twice: neither read is right alone (DEVLOG 2026-12-16).

    Power Query reads these files through the Access engine, which gives each column one type.
    Read without headers, the header row makes every column text, dates in the *machine's* format:
    the model parses them in its own culture (en-US), so a day-first machine got days and months
    swapped, and blanks after the 12th. Read with headers, dates and numbers are real values, but
    a column that starts with numbers loses its texts, and a header's ``.`` comes back as ``#``.
    So names and text columns come from the first read, every other column from the second. (A
    table of texts only needs the first one: ``_excel``'s usual query.)
    """

    texts = [c.source_column for c in columns if c.data_type is PBIDataType.STRING]
    values = [c.source_column for c in columns if c.data_type is not PBIDataType.STRING]
    steps = [
        f"TextSource = {_excel_workbook(path, headers=False)}",
        f"AsText = Table.PromoteHeaders({_excel_item('TextSource', name)}, [PromoteAllScalars=true])",
        f"ValueSource = {_excel_workbook(path, headers=True)}",
        f"AsValues = Table.FromColumns(Table.ToColumns({_excel_item('ValueSource', name)}), Table.ColumnNames(AsText))",
    ]
    if not texts:
        return _finish(steps, "AsValues", columns)
    steps += [
        f"TextColumns = {_m_list(texts)}",
        f"ValueColumns = {_m_list(values)}",
        (
            "Combined = Table.FromColumns(Table.ToColumns(Table.SelectColumns(AsText, TextColumns)) & "
            "Table.ToColumns(Table.SelectColumns(AsValues, ValueColumns)), TextColumns & ValueColumns)"
        ),
    ]
    return _finish(steps, "Combined", columns)


def _excel_workbook(path: str, headers: bool) -> str:
    return f'Excel.Workbook(File.Contents("{_esc(path)}"), {"true" if headers else "null"}, true)'


def _excel_item(source: str, name: str) -> str:
    # Match by name across any kind (Sheet/Table/DefinedName); a hardcoded Kind="Sheet" fails
    # when the workbook exposes the data as an Excel table or named range.
    return f'Table.SelectRows({source}, each [Name] = "{_esc(name)}"){{0}}[Data]'


def _m_list(names: list[str]) -> str:
    return "{" + ", ".join(f'"{_esc(n)}"' for n in names) + "}"


def _finish(steps: list[str], last_step: str, columns: list[PBIColumn]) -> str:
    """Assemble a let/in query, adding a type-transform step so loaded types match the model.

    File sources (CSV/Excel) load every column as text after PromoteHeaders; without this the
    model column would render as text despite its declared data type.
    """

    transform = _type_transform(columns, last_step)
    if transform:
        steps.append(transform)
        last_step = "Typed"
    body = ",\n    ".join(steps)
    return f"let\n    {body}\nin\n    {last_step}"


def _type_transform(columns: list[PBIColumn], source_step: str) -> str:
    pairs = [
        f'{{"{_esc(c.source_column)}", {_M_TYPES.get(c.data_type, "type any")}}}' for c in columns
    ]
    if not pairs:
        return ""
    return f"Typed = Table.TransformColumnTypes({source_step}, {{{', '.join(pairs)}}})"


def _db(
    func: str,
    connection: TableauConnection,
    relation: TableauRelation,
    default_schema: str | None,
) -> str:
    """Database navigation query; a None ``default_schema`` uses the connection's, then dbo."""

    schema, item = _schema_item(connection, relation, default_schema=default_schema)
    server = _esc(connection.server or "")
    database = _esc(connection.dbname or "")
    return (
        "let\n"
        f'    Source = {func}("{server}", "{database}"),\n'
        f'    Navigation = Source{{[Schema="{_esc(schema)}",Item="{_esc(item)}"]}}[Data]\n'
        "in\n"
        "    Navigation"
    )


def _schema_item(
    connection: TableauConnection,
    relation: TableauRelation,
    default_schema: str | None = None,
) -> tuple[str, str]:
    """Resolve (schema, table) from a relation's '[schema].[table]' id."""

    default_schema = default_schema or connection.schema_name or "dbo"
    table = relation.table
    if table and "].[" in table:
        left, _, right = table.partition("].[")
        return strip_brackets(left + "]"), strip_brackets("[" + right)
    if table:
        return default_schema, strip_brackets(table)
    return default_schema, relation.name


def _esc(text: str) -> str:
    """Escape a value for an M double-quoted string literal."""

    return text.replace('"', '""')
