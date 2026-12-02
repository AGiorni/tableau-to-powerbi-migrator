"""Deterministic mapping from the Tableau IR to the Power BI IR.

Maps datasources to tables (one per relation), physical columns to typed columns with a real
Power Query partition, Tableau joins to relationships, and calculated fields to measures with a
placeholder DAX body that the expression-translation stage fills in.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from t2pbi.ingest.extracts import ExportedTable, table_for
from t2pbi.ir.powerbi_ir import (
    Cardinality,
    CrossFilter,
    PBIColumn,
    PBIDataType,
    PBIMeasure,
    PBIModel,
    PBIPartition,
    PBIRelationship,
    PBITable,
    SummarizeBy,
)
from t2pbi.ir.tableau_ir import (
    ColumnOrigin,
    TableauCalculatedField,
    TableauColumn,
    TableauConnection,
    TableauDatasource,
    TableauDataType,
    TableauFilter,
    TableauRelation,
    TableauRole,
    TableauWorkbook,
    counted_table,
    strip_brackets,
)
from t2pbi.mapping import data_colors, date_levels, kpi_labels
from t2pbi.mapping.number_formats import power_bi_format
from t2pbi.mapping.powerquery import build_m_source, csv_file_source
from t2pbi.mapping.report import IssueSeverity, MigrationReport

_DATATYPE_MAP: dict[TableauDataType, PBIDataType] = {
    TableauDataType.INTEGER: PBIDataType.INT64,
    TableauDataType.REAL: PBIDataType.DOUBLE,
    TableauDataType.STRING: PBIDataType.STRING,
    TableauDataType.BOOLEAN: PBIDataType.BOOLEAN,
    TableauDataType.DATE: PBIDataType.DATE_TIME,
    TableauDataType.DATETIME: PBIDataType.DATE_TIME,
    TableauDataType.UNKNOWN: PBIDataType.STRING,
}

_AGGREGATION_MAP: dict[str, SummarizeBy] = {
    "Sum": SummarizeBy.SUM,
    "Count": SummarizeBy.COUNT,
    "CountD": SummarizeBy.COUNT,
    "Avg": SummarizeBy.AVERAGE,
    "Min": SummarizeBy.MIN,
    "Max": SummarizeBy.MAX,
}

# Placeholder body for a measure whose DAX has not been translated yet. Valid DAX so the model
# still opens; the real expression is produced by the expression-translation stage.
UNTRANSLATED_DAX = "BLANK()"

# Display folder of the measures that stand for Tableau parameters; the expression translator
# lists the measures in it to the LLM as the parameters' names.
PARAMETERS_FOLDER = "Parameters"

_DATE_LITERAL = re.compile(r"^#(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?)?#$")

# Connection classes whose data is loaded from a file and needs strict type conversion.
_FILE_SOURCES = {"textscan", "excel-direct"}


@dataclass
class MappingResult:
    """Output of the model-mapping stage."""

    model: PBIModel
    # Calculated fields awaiting DAX translation, keyed by "<table>::<measure>".
    pending_expressions: dict[str, TableauCalculatedField] = field(default_factory=dict)


def map_model(
    workbook: TableauWorkbook,
    report: MigrationReport,
    extracts: dict[str, dict[str, ExportedTable]] | None = None,
) -> MappingResult:
    """Map a Tableau workbook IR to a Power BI model IR (data-model structure only).

    ``extracts``: the CSV files a packaged workbook's extracts were unpacked to (datasource name
    -> extract table -> file). A table they cover loads from its file instead of the workbook's
    own connection, which points at the author's machine."""

    model = PBIModel(name=workbook.source_name)
    pending: dict[str, TableauCalculatedField] = {}

    for ds in workbook.datasources:
        tables, relationships = _map_datasource(ds, report, pending, (extracts or {}).get(ds.name, {}))
        kept = [t for t in tables if t.columns or t.measures]
        for skipped in (t for t in tables if not (t.columns or t.measures)):
            report.add(
                IssueSeverity.WARNING,
                "model",
                skipped.name,
                "Table produced no columns or measures and was skipped.",
            )
        model.tables.extend(kept)
        kept_names = {t.name for t in kept}
        model.relationships.extend(
            r for r in relationships if r.from_table in kept_names and r.to_table in kept_names
        )

    _add_row_count_measures(workbook, model, report)
    _add_parameter_measures(workbook, model, report)
    _add_date_level_columns(workbook, model, report)
    _add_quick_calc_measures(workbook, model, report)
    kpi_labels.add_label_measures(workbook, model)
    data_colors.add_colour_measures(workbook, model)
    return MappingResult(model=model, pending_expressions=pending)


def _add_quick_calc_measures(workbook: TableauWorkbook, model: PBIModel, report: MigrationReport) -> None:
    """A measure for each quick table calculation the sheets put on a shelf or a mark (percent
    of total, running total, difference), written by :mod:`quick_calcs`; the visual mapper binds
    it in place of the plain aggregate."""

    from t2pbi.mapping.quick_calcs import QUICK_CALCS, quick_calc, sort_columns
    from t2pbi.mapping.visual_mapper import field_resolver  # visual_mapper imports this module

    resolve = field_resolver(workbook, model)
    sort_by = sort_columns(model)
    tables = {t.name: t for t in model.tables}
    taken = {m.name.casefold(): m for t in model.tables for m in t.measures}
    taken.update({c.name.casefold(): None for t in model.tables for c in t.columns})
    for ws in workbook.worksheets:
        for ref in [*ws.rows, *ws.cols, *(e.field for e in ws.encodings)]:
            if ref.table_calc not in QUICK_CALCS:
                continue
            calc = quick_calc(ws, ref, resolve, sort_by)
            if calc is None or calc.table not in tables:
                continue
            existing = taken.get(calc.name.casefold(), ...)
            if existing is not ...:
                if existing is None or existing.expression != calc.dax:
                    report.add(IssueSeverity.WARNING, "model", calc.name,
                               "A quick table calculation's measure would clash with a field of this name; "
                               "the sheet shows the plain aggregate.")
                continue
            measure = PBIMeasure(name=calc.name, expression=calc.dax, format_string=calc.format_string)
            tables[calc.table].measures.append(measure)
            taken[calc.name.casefold()] = measure


def _add_date_level_columns(workbook: TableauWorkbook, model: PBIModel, report: MigrationReport) -> None:
    """A calculated column for each date level the sheets use (``date_levels``): on a shelf, in
    a filter, or as a sort. Only dates of the model get them; a day level of a date without a
    time is the date itself."""

    names = workbook.display_names()
    date_only = {f.display_name for ds in workbook.datasources for f in [*ds.columns, *ds.calculated_fields]
                 if f.datatype is TableauDataType.DATE}
    used: dict[str, list[str]] = {}
    for ws in workbook.worksheets:
        refs = [*ws.rows, *ws.cols, *(e.field for e in ws.encodings), *(f.field for f in ws.filters),
                *(r for s in ws.sorts for r in (s.by, s.dimension) if r is not None)]
        for ref in refs:
            code = ref.aggregation
            if code not in date_levels.SHELF_CODES:
                continue
            codes = used.setdefault(names.get(ref.field, ref.field), [])
            wanted = [*date_levels.needed(code)]
            if any(f.field is ref for f in ws.filters) and code in date_levels.FILTER_LEVELS:
                wanted.append(date_levels.FILTER_LEVELS[code])
            codes.extend(c for c in wanted if c not in codes)
    measures = {m.name.casefold() for t in model.tables for m in t.measures}
    for date, codes in used.items():
        table = next((t for t in model.tables
                      if any(c.name == date and c.data_type is PBIDataType.DATE_TIME for c in t.columns)), None)
        if table is None:
            continue
        ref = _column_ref(table.name, date)
        existing = {c.name.casefold() for c in table.columns}
        for code in codes:
            if code == "tdy" and date in date_only:
                continue  # the date column is already the day
            level = date_levels.LEVELS[code]
            name = date_levels.level_column(date, code)
            if name.casefold() in existing:
                continue  # already there (another sheet, or the source has it)
            if name.casefold() in measures:
                report.add(IssueSeverity.WARNING, "model", name,
                           "A measure already has this name, so this date level isn't migrated.")
                continue
            table.columns.append(PBIColumn(
                name=name, data_type=level.data_type, source_column="", summarize_by=SummarizeBy.NONE,
                expression=date_levels.level_dax(code, ref), format_string=level.format_string,
                is_hidden=level.hidden,
                sort_by_column=date_levels.level_column(date, level.sort_by) if level.sort_by else None,
            ))
            existing.add(name.casefold())


def _add_parameter_measures(workbook: TableauWorkbook, model: PBIModel, report: MigrationReport) -> None:
    """Each Tableau parameter becomes a measure returning the value it was saved with, so the
    calculations that read it ("[Parameters].[Current Year]") translate to DAX that works and
    shows what the workbook showed. Without one the LLM invented a column for it, and every such
    measure failed in the engine (12 of 14 corpus workbooks). The reader can't change the value
    yet: a what-if parameter (a table, a slicer, and this measure reading the selection) would
    keep the measure's name."""

    if not workbook.parameters or not model.tables:
        return
    home = model.tables[0]
    fixed, unread = [], []
    for param in workbook.parameters:
        dax = _dax_literal(param.current_value or "", _DATATYPE_MAP[param.datatype])
        if dax is None:
            unread.append(param.display_name)
            continue
        home.measures.append(PBIMeasure(
            name=param.display_name, expression=dax, display_folder=PARAMETERS_FOLDER,
            description="Tableau parameter, fixed at the value the workbook was saved with.",
        ))
        fixed.append(param.display_name)
    if fixed:
        report.add(IssueSeverity.WARNING, "model", PARAMETERS_FOLDER,
                   "Tableau parameters migrated as measures fixed at their saved value (they can't be "
                   "changed in the report yet): " + ", ".join(fixed) + ".")
    if unread:
        report.add(IssueSeverity.WARNING, "model", PARAMETERS_FOLDER,
                   "Tableau parameters not migrated (their value couldn't be read); calculations using "
                   "them won't translate: " + ", ".join(unread) + ".")


def row_count_measure_name(counted: str) -> str:
    """The measure added for Tableau's row count of logical table ``counted``, named as Tableau's
    data pane shows that field ("Orders (Count)")."""

    return f"{counted} (Count)"


def _add_row_count_measures(workbook: TableauWorkbook, model: PBIModel, report: MigrationReport) -> None:
    """Tableau counts a logical table's rows with a built-in field; Power BI has none, so each
    table that a sheet counts gets a ``COUNTROWS`` measure (a count of one column would miss its
    blank rows)."""

    wanted: list[str] = []
    for ws in workbook.worksheets:
        for ref in [*ws.rows, *ws.cols, *ws.measure_names, *(e.field for e in ws.encodings)]:
            table = counted_table(ref)
            if table is not None and table not in wanted:
                wanted.append(table)
    existing = {m.name for t in model.tables for m in t.measures}
    for counted in wanted:
        target = _count_target(counted, model, workbook)
        if target is None:
            report.add(
                IssueSeverity.WARNING, "model", counted,
                f"Tableau counts the rows of {counted!r}, but no migrated table matches it; the count is left out.",
            )
            continue
        name = row_count_measure_name(counted)
        if name in existing:
            continue
        quoted = target.name.replace("'", "''")
        target.measures.append(PBIMeasure(name=name, expression=f"COUNTROWS('{quoted}')", format_string="#,0"))
        existing.add(name)


def _count_target(counted: str, model: PBIModel, workbook: TableauWorkbook) -> PBITable | None:
    """The table a Tableau row count refers to: the one named after its logical table; for a
    single-table datasource, which is named after the datasource instead, the table of the
    datasource that has that logical table; else the model's only table."""

    names = {counted, _sanitize_name(counted)}
    for ds in workbook.datasources:
        if len(ds.relations) == 1 and ds.relations[0].name == counted:
            names.add(_sanitize_name(ds.display_name))
    for table in model.tables:
        if table.name in names:
            return table
    return model.tables[0] if len(model.tables) == 1 else None


def _map_datasource(
    ds: TableauDatasource,
    report: MigrationReport,
    pending: dict[str, TableauCalculatedField],
    exported: dict[str, ExportedTable] | None = None,
) -> tuple[list[PBITable], list[PBIRelationship]]:
    """Map one datasource to one or more tables (one per relation) plus relationships."""

    relations = ds.relations or [_synthetic_relation(ds)]
    conn_by_name = {c.name: c for c in ds.connections if c.name}
    sole_conn = ds.connections[0] if len(ds.connections) == 1 else None
    single_table = len(relations) <= 1
    primary = relations[0].name

    # Group physical columns by the relation they originate from.
    grouped: dict[str, list[PBIColumn]] = {r.name: [] for r in relations}
    groups: list[tuple[PBIColumn, TableauColumn, str]] = []
    needed = _needed_hidden_columns(ds)
    for col in ds.columns:
        if col.hidden and col.name not in needed:
            continue
        origin = ds.column_origins.get(col.name)
        target = origin.table if origin and origin.table in grouped else primary
        mapped = _map_column(col, origin)
        mapped.is_hidden = col.hidden
        grouped[target].append(mapped)
        if col.group_of:
            groups.append((mapped, col, target))

    tables: list[PBITable] = []
    # Partition sources are built last (see below) so type transforms include hidden key columns.
    table_sources: dict[str, tuple[TableauRelation, TableauConnection | None]] = {}
    for relation in relations:
        table_name = _sanitize_name(ds.display_name if single_table else relation.name)
        columns = grouped.get(relation.name, [])
        measures = _map_measures(table_name, ds, pending) if relation.name == primary else []
        tables.append(PBITable(name=table_name, columns=columns, measures=measures, source_datasource=ds.name))
        table_sources[table_name] = (
            relation,
            conn_by_name.get(relation.connection_name) or sole_conn,
        )

    # Groups are computed in the model from the column they group, a calculated column each.
    names = {r.name: _sanitize_name(ds.display_name if single_table else r.name) for r in relations}
    by_internal = {c.name: c for c in ds.columns}
    for column, group, relation_name in groups:
        source = by_internal.get(group.group_of or "")
        table = next(t for t in tables if t.name == names[relation_name])
        source_column = next((c for c in table.columns if source and c.name == source.display_name), None)
        dax = _group_dax(table.name, source_column, group) if source_column else None
        if dax is None:
            report.add(IssueSeverity.WARNING, "model", f"{table.name}.{column.name}",
                       f"Group of {strip_brackets(group.group_of or '')} not migrated (its column or members "
                       "couldn't be read); left blank.")
            table.columns.remove(column)
            continue
        column.expression, column.data_type, column.summarize_by = dax, PBIDataType.STRING, SummarizeBy.NONE

    _map_row_level_calculations(ds, tables, names, primary, pending)
    _map_sets(ds, tables, report)

    relationships = _map_joins(ds, single_table, report)
    sources = {strip_brackets(name): origin.source_column for name, origin in ds.column_origins.items()
               if origin.source_column}
    _ensure_relationship_columns(tables, relationships, sources)

    # Build partitions after columns (incl. hidden keys) are final so M types the whole table.
    flattened = flattened_table([r.name for r in relations], exported) if exported else None
    for table in tables:
        relation, connection = table_sources[table.name]
        unpacked = (table_for(relation.name, exported, single_table) or flattened) if exported else None
        if unpacked is not None:
            # A flattened extract repeats a joined table's rows once per row of the primary one:
            # keep its own columns, once each, so it can be the "one" side of its relationship.
            lookup = flattened is not None and unpacked is flattened and relation.name != primary
            table.partition = _extract_partition(table, unpacked, report, distinct=lookup)
        else:
            if exported:
                report.add(
                    IssueSeverity.WARNING, "model", table.name,
                    "The workbook's extract has no table for this one; it keeps the workbook's own "
                    "connection, which points at the author's files.",
                )
            table.partition = _build_partition(relation, connection, table, report)

    return tables, relationships


def _extract_partition(
    table: PBITable, unpacked: ExportedTable, report: MigrationReport, distinct: bool = False
) -> PBIPartition:
    """Load a table from the CSV its extract table was unpacked to. Each column is matched to
    the file's header by its source name, else its own name; one the file lacks stays in the
    model, filled with blanks, and is reported. ``distinct``: keep only the table's columns, each
    row once (a joined table read from a flattened extract)."""

    header = set(unpacked.columns)
    # Tableau can keep a source name padded the way the original file had it ("\nOrder Date   ")
    # while its extract holds the clean column ("Order Date"): match ignoring whitespace, when
    # that names exactly one column of the file.
    by_words: dict[str, list[str]] = {}
    for name in unpacked.columns:
        by_words.setdefault(_words(name), []).append(name)
    present, absent = [], []
    for i, column in enumerate(table.columns):
        if column.expression is not None:  # a calculated column: computed in the model, not loaded
            continue
        if column.source_column not in header:
            loose = by_words.get(_words(column.source_column), [])
            if column.name in header:
                column = column.model_copy(update={"source_column": column.name})
            elif len(loose) == 1:
                column = column.model_copy(update={"source_column": loose[0]})
            table.columns[i] = column
        (present if column.source_column in header else absent).append(column)
    if absent:
        report.add(
            IssueSeverity.WARNING, "model", table.name,
            "Not in the workbook's extract, so left blank: " + ", ".join(c.name for c in absent) + ".",
        )
    report.add(
        IssueSeverity.INFO, "model", table.name,
        f"Loads from the data packaged in the workbook ({Path(unpacked.path).name}, {unpacked.rows:,} rows).",
    )
    return PBIPartition(name=f"{table.name}-partition",
                        m_source=csv_file_source(unpacked.path, present, absent, distinct=distinct))


def flattened_table(relation_names: list[str], tables: dict[str, ExportedTable]) -> ExportedTable | None:
    """The one table an extract stores a multi-table datasource in, flattened (Tableau's single
    "Extract" table holding every joined table's columns), or None when the extract keeps a table
    per logical table."""

    if len(relation_names) < 2 or len(tables) != 1:
        return None
    if any(table_for(name, tables, single_table=False) is not None for name in relation_names):
        return None
    return next(iter(tables.values()))


def _group_dax(table: str, source: PBIColumn, group: TableauColumn) -> str | None:
    """A Tableau group as DAX: each bin's label for its members, any other member as itself
    (Tableau leaves an ungrouped member under its own name). None if a member can't be read."""

    ref = "'" + table.replace("'", "''") + "'[" + source.name.replace("]", "]]") + "]"
    branches: list[str] = []
    for b in group.bins:
        values = [_dax_literal(m, source.data_type) for m in b.members if m is not None]
        if any(v is None for v in values) or b.label is None:
            return None
        conditions = [f"{ref} IN {{{', '.join(v for v in values if v is not None)}}}"] if values else []
        if None in b.members:
            conditions.append(f"ISBLANK({ref})")
        if conditions:
            label = _dax_literal(b.label, PBIDataType.STRING)
            branches.append(f"{' || '.join(conditions)}, {label}")
    if not branches:
        return None
    other = ref if source.data_type is PBIDataType.STRING else f"CONVERT({ref}, STRING)"
    return f"SWITCH(TRUE(), {', '.join(branches)}, {other})"


def _dax_literal(member: str, data_type: PBIDataType) -> str | None:
    """A Tableau member or value (``"East"``, ``18``, ``true``, ``#2024-12-29#``) as a DAX
    literal of ``data_type``; None if it doesn't read as one."""

    text = member[1:-1].replace('""', '"') if len(member) >= 2 and member[0] == member[-1] == '"' else member
    if data_type is PBIDataType.STRING:
        return '"' + text.replace('"', '""') + '"'
    if data_type in (PBIDataType.INT64, PBIDataType.DOUBLE, PBIDataType.DECIMAL):
        return text if re.fullmatch(r"-?\d+(\.\d+)?", text) else None
    if data_type is PBIDataType.BOOLEAN:
        return {"true": "TRUE()", "false": "FALSE()"}.get(text.lower())
    if data_type is PBIDataType.DATE_TIME and (m := _DATE_LITERAL.match(text)):
        y, mo, d, h, mi, s = m.groups()
        date = f"DATE({int(y)}, {int(mo)}, {int(d)})"
        return f"{date} + TIME({int(h)}, {int(mi)}, {int(s)})" if h else date
    return None


def _words(name: str) -> str:
    """A name with its whitespace collapsed: newlines, tabs and runs of spaces are one space."""

    return " ".join(name.split())


def _ensure_relationship_columns(
    tables: list[PBITable], relationships: list[PBIRelationship], sources: dict[str, str] | None = None
) -> None:
    """Guarantee both key columns of each relationship exist, adding hidden ones if needed.

    Tableau exposes a join key on only one side when the other side's key is not a workbook
    field (or is a hidden one); Power BI requires the column on both sides, so we add it (hidden)
    with a type mirrored from the known side. ``sources``: Tableau column name -> its column in
    the source. A key Tableau renamed to tell it from another table's ("Order ID (Returns)") is
    still "Order ID" in the source, and that's the column the table must load.
    """

    by_name = {t.name: t for t in tables}
    for rel in relationships:
        from_table = by_name.get(rel.from_table)
        to_table = by_name.get(rel.to_table)
        rel.from_column = _ensure_key_column(from_table, rel.from_column, to_table, rel.to_column, sources or {})
        rel.to_column = _ensure_key_column(to_table, rel.to_column, from_table, rel.from_column, sources or {})


def _ensure_key_column(
    table: PBITable | None,
    column: str,
    other_table: PBITable | None,
    other_column: str,
    sources: dict[str, str],
) -> str:
    """The name of ``table``'s column for the key ``column``, added hidden if the table lacks it.

    A column the table already has is reused: the same name, the same name in another case
    (Power BI names ignore case, so a second one wouldn't load), or one loading the same source
    column (a key Tableau shows under a caption: "state" is the column "State").
    """

    if table is None:
        return column
    source = sources.get(column, column)
    existing = (
        next((c for c in table.columns if c.name == column), None)
        or next((c for c in table.columns if c.name.casefold() == column.casefold()), None)
        or next((c for c in table.columns if c.source_column == source), None)
    )
    if existing is not None:
        return existing.name
    data_type = _column_type(other_table, other_column) or PBIDataType.INT64
    table.columns.append(
        PBIColumn(
            name=column,
            data_type=data_type,
            source_column=source,
            summarize_by=SummarizeBy.NONE,
            is_hidden=True,
        )
    )
    return column


def _column_type(table: PBITable | None, column: str) -> PBIDataType | None:
    if table is None:
        return None
    return next((c.data_type for c in table.columns if c.name == column), None)


def _synthetic_relation(ds: TableauDatasource) -> TableauRelation:
    """Build a single relation for datasources that expose no explicit <relation> element."""

    conn = ds.connections[0] if ds.connections else None
    return TableauRelation(name=ds.display_name, connection_name=conn.name if conn else None)


def _map_measures(
    table_name: str,
    ds: TableauDatasource,
    pending: dict[str, TableauCalculatedField],
) -> list[PBIMeasure]:
    return [_map_calculated_field(table_name, calc, pending) for calc in ds.calculated_fields if not calc.row_level]


def _map_row_level_calculations(
    ds: TableauDatasource,
    tables: list[PBITable],
    table_of_relation: dict[str, str],
    primary: str,
    pending: dict[str, TableauCalculatedField],
) -> None:
    """A row-level calculation becomes a calculated column (its DAX comes from the expression
    stage, BLANK() until then): Power BI can put a column on an axis, a legend, a slicer or a
    filter and aggregate it, none of which a measure allows. Its table is the one whose columns
    it reads (the primary one when it reads several, or none), so its row context is right."""

    by_name = {t.name: t for t in tables}
    relation_of = {strip_brackets(name): origin.table for name, origin in ds.column_origins.items()}
    for calc in (c for c in ds.calculated_fields if c.row_level):
        read = {relation_of[r] for r in re.findall(r"\[([^\]]+)\]", calc.formula) if r in relation_of}
        relation = next(iter(read)) if len(read) == 1 else primary
        table = by_name.get(table_of_relation.get(relation, "")) or by_name[table_of_relation[primary]]
        data_type = _DATATYPE_MAP[calc.datatype]
        numeric = data_type in (PBIDataType.INT64, PBIDataType.DOUBLE, PBIDataType.DECIMAL)
        summarize = (_AGGREGATION_MAP.get(calc.aggregation or "", SummarizeBy.SUM)
                     if calc.role is TableauRole.MEASURE and numeric else SummarizeBy.NONE)
        constant = constant_dax(calc.formula)
        table.columns.append(PBIColumn(
            name=calc.display_name, data_type=data_type, source_column="", summarize_by=summarize,
            expression=constant or UNTRANSLATED_DAX,
            description=None if constant else f"TODO: translate from Tableau calc: {calc.formula}",
            format_string=_number_format(calc),
        ))
        if constant is None:
            pending[f"{table.name}::{calc.display_name}"] = calc


_SET_RANKING = re.compile(r"^\s*(SUM|AVG|MIN|MAX|COUNT)\s*\(\s*\[([^\]]+)\]\s*\)\s*$", re.IGNORECASE)
_GROUP_AGGREGATE = {"sum": "SUMX", "avg": "AVERAGEX", "min": "MINX", "max": "MAXX", "count": "COUNTAX"}


def _map_sets(ds: TableauDatasource, tables: list[PBITable], report: MigrationReport) -> None:
    """Each set becomes a TRUE/FALSE calculated column on its field's table: TRUE for the rows
    whose member is in the set, as Tableau's in/out. Formulas test it (``IF [State Set]``) and
    shelves split by it. A top/bottom N set ranks the members once, at refresh, by its
    expression; a set filled by a set action is saved empty, so FALSE. The DAX avoids
    CALCULATE: in a calculated column its context transition depends on every column of the
    table, and two such columns in one table are a circular dependency."""

    shown = {strip_brackets(f.name): f.display_name for f in [*ds.columns, *ds.calculated_fields]}
    for tset in ds.sets:
        rule = tset.rule
        level = shown.get(rule.field.field, rule.field.field)
        table = next((t for t in tables if any(c.name == level for c in t.columns)), None)
        column = next((c for c in table.columns if c.name == level), None) if table else None
        dax = _set_dax(table, column, rule, shown) if table and column else None
        if dax is None:
            report.add(IssueSeverity.WARNING, "model", tset.display_name,
                       f"Set on {level} not migrated (its field isn't a column, or its rule can't be "
                       "read); formulas and shelves using it won't resolve.")
            continue
        assert table is not None
        table.columns.append(PBIColumn(name=tset.display_name, data_type=PBIDataType.BOOLEAN, source_column="",
                                       summarize_by=SummarizeBy.NONE, expression=dax))


def _set_dax(table: PBITable, column: PBIColumn, rule: TableauFilter, shown: dict[str, str]) -> str | None:
    ref = _column_ref(table.name, column.name)
    if rule.kind in ("include", "exclude"):
        if not rule.members:
            return "FALSE()" if rule.kind == "include" else "TRUE()"
        values = [_dax_literal(m, column.data_type) for m in rule.members if m is not None]
        if any(v is None for v in values):
            return None
        tests = [f"{ref} IN {{{', '.join(v for v in values if v is not None)}}}"] if values else []
        if None in rule.members:
            tests.append(f"ISBLANK({ref})")
        test = " || ".join(tests)
        return test if rule.kind == "include" else f"NOT({test})"
    ranking = _SET_RANKING.match(rule.by or "")
    if ranking is None or not rule.count:
        return None
    measured = shown.get(ranking.group(2), ranking.group(2))
    if not any(c.name == measured for c in table.columns):
        return None
    aggregate = _GROUP_AGGREGATE[ranking.group(1).lower()]
    order = "DESC" if rule.kind == "top" else "ASC"
    return (
        f"VAR __ranked = TOPN({rule.count}, GROUPBY('{_quoted(table.name)}', {ref}, "
        f"\"@by\", {aggregate}(CURRENTGROUP(), {_column_ref(table.name, measured)})), [@by], {order})\n"
        f"RETURN {ref} IN SELECTCOLUMNS(__ranked, \"@member\", {ref})"
    )


def _quoted(name: str) -> str:
    return name.replace("'", "''")


def _column_ref(table: str, column: str) -> str:
    return "'" + _quoted(table) + "'[" + column.replace("]", "]]") + "]"


def _map_joins(
    ds: TableauDatasource, single_table: bool, report: MigrationReport
) -> list[PBIRelationship]:
    if single_table or not ds.joins:
        return []
    relationships: list[PBIRelationship] = []
    for join in ds.joins:
        from_table = _sanitize_name(join.left_table)
        to_table = _sanitize_name(join.right_table)
        relationships.append(
            PBIRelationship(
                name=str(uuid.uuid4()),
                from_table=from_table,
                from_column=join.left_column,
                to_table=to_table,
                to_column=join.right_column,
                cardinality=Cardinality.MANY_TO_ONE,
                cross_filter=CrossFilter.SINGLE,
            )
        )
        report.add(
            IssueSeverity.WARNING,
            "model",
            f"{from_table} -> {to_table}",
            "Relationship inferred from a Tableau join; verify cardinality and filter direction.",
            detail=f"{join.left_table}[{join.left_column}] {join.join_type} {join.right_table}[{join.right_column}]",
        )
    return relationships


def _needed_hidden_columns(ds: TableauDatasource) -> set[str]:
    """The hidden columns a calculation or group of ``ds`` is built from.

    Tableau authors hide the columns their calculations use, and an extract can hold a column
    materialised from a calculation since deleted (sales_forecast: ``[Calculation_13271…]``,
    hidden, no caption, read by "Amount (+ Amp)"). Left out of the model, the DAX has nothing to
    reference: the model answers BLANK() or guesses another field. They load hidden instead."""

    hidden = [c.name for c in ds.columns if c.hidden]
    if not hidden:
        return set()
    formulas = "\n".join(c.formula or "" for c in ds.calculated_fields)
    grouped = {c.group_of for c in ds.columns if c.group_of}
    return {name for name in hidden if name in formulas or name in grouped}


def _map_column(col: TableauColumn, origin: ColumnOrigin | None) -> PBIColumn:
    data_type = _DATATYPE_MAP.get(col.datatype, PBIDataType.STRING)
    summarize = SummarizeBy.NONE
    if col.role is TableauRole.MEASURE:
        summarize = _AGGREGATION_MAP.get(col.aggregation or "", SummarizeBy.SUM)
    source_column = origin.source_column if origin else col.display_name
    return PBIColumn(
        name=col.display_name,
        data_type=data_type,
        source_column=source_column,
        summarize_by=summarize,
        format_string=_number_format(col),
    )


def _number_format(field: TableauColumn | TableauCalculatedField) -> str | None:
    """The field's Tableau number format as Power BI's (a sum of it is shown the same way)."""

    if field.datatype not in (TableauDataType.INTEGER, TableauDataType.REAL):
        return None
    return power_bi_format(field.default_format)


def _map_calculated_field(
    table_name: str,
    calc: TableauCalculatedField,
    pending: dict[str, TableauCalculatedField],
) -> PBIMeasure:
    if (constant := constant_dax(calc.formula)) is not None:
        return PBIMeasure(name=calc.display_name, expression=constant, format_string=_number_format(calc))
    measure = PBIMeasure(
        name=calc.display_name,
        expression=UNTRANSLATED_DAX,
        format_string=_number_format(calc),
        description=f"TODO: translate from Tableau calc: {calc.formula}",
    )
    pending[f"{table_name}::{calc.display_name}"] = calc
    return measure


# A constant: 0, -1.5, or MIN/MAX/AVG/ATTR of one (MIN(1), AVG(0)), the layout tricks Tableau
# authors type on a shelf to space out marks. Not SUM(1): it counts rows.
_CONSTANT = re.compile(r"^\s*(?:(?:MIN|MAX|AVG|ATTR)\s*\(\s*(-?\d+(?:\.\d+)?)\s*\)|(-?\d+(?:\.\d+)?))\s*$",
                       re.IGNORECASE)


def constant_dax(formula: str | None) -> str | None:
    """A formula that is a number, or an aggregate of one other than SUM, as that number: the
    input answers it, so no translation is asked for (the model once answered AVG(0) with
    "0娱乐主管", which fails every visual that uses it)."""

    m = _CONSTANT.match(formula or "")
    return None if m is None else m.group(1) or m.group(2)


def _build_partition(
    relation: TableauRelation,
    connection: TableauConnection | None,
    table: PBITable,
    report: MigrationReport,
) -> PBIPartition:
    """Build a table partition with a real Power Query source when the connection is supported."""

    loaded = [c for c in table.columns if c.expression is None]  # calculated columns aren't in the source
    m_source, warning = build_m_source(connection, relation, loaded)
    if warning:
        report.add(IssueSeverity.WARNING, "model", table.name, warning)
    elif connection is not None and connection.cls in _FILE_SOURCES:
        # File data is typed strictly (matching Tableau's declared types); Power BI surfaces any
        # unconvertible values as an "Errors in <table>" query rather than silently nulling them.
        report.add(
            IssueSeverity.INFO,
            "model",
            table.name,
            f"Columns are type-converted from a file source; review the 'Errors in {table.name}' "
            "query in Power BI for values that don't match their migrated type (e.g. codes typed "
            "as numbers).",
        )
    return PBIPartition(name=f"{table.name}-partition", m_source=m_source)


def _sanitize_name(name: str) -> str:
    """Make a name safe for use as a TMDL/TOM object name."""

    cleaned = re.sub(r"\s+", " ", name).strip()
    return cleaned or f"Table_{uuid.uuid4().hex[:8]}"
