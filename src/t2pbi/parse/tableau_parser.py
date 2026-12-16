"""Turn a loaded Tableau workbook XML tree into the Tableau IR.

This is a deterministic, best-effort parser. It reads the ``<datasources>`` block (columns,
calculated fields, connections, parameters) and a lightweight view of worksheets/dashboards.
Unknown or unsupported constructs are skipped rather than raising, so partial workbooks still
produce a usable IR.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from lxml import etree

from t2pbi.ingest.loader import LoadedWorkbook
from t2pbi.ir.tableau_ir import (
    ColumnOrigin,
    TableauBin,
    TableauCalculatedField,
    TableauColumn,
    TableauConnection,
    TableauDashboard,
    TableauDashboardZone,
    TableauDatasource,
    TableauDataType,
    TableauEncoding,
    TableauExtract,
    TableauFieldRef,
    TableauFilter,
    TableauJoin,
    TableauParameter,
    TableauRelation,
    TableauRole,
    TableauSet,
    TableauSort,
    TableauTextRun,
    TableauWorkbook,
    TableauWorksheet,
    TableCalcAddressing,
    strip_brackets,
)

_PARAMETERS_DATASOURCE = "Parameters"
_USER_NS = "http://www.tableausoftware.com/xml/user"
_LOD_PATTERN = re.compile(r"\{\s*(FIXED|INCLUDE|EXCLUDE)\b", re.IGNORECASE)


def parse_workbook(loaded: LoadedWorkbook) -> TableauWorkbook:
    """Build a :class:`TableauWorkbook` IR from a loaded workbook."""

    root = loaded.root
    datasources: list[TableauDatasource] = []
    parameters: list[TableauParameter] = []

    for ds_el in root.findall("./datasources/datasource"):
        if _is_parameters_datasource(ds_el):
            parameters.extend(_parse_parameters(ds_el))
            continue
        datasources.append(_parse_datasource(ds_el))
    _unique_calculation_names(datasources)
    _add_sheet_calculations(root, datasources)
    _unique_parameter_names(parameters, datasources)
    _classify_row_level(datasources)

    hidden = _hidden_sheets(root)
    shown = _parameter_texts(root)
    palettes = _datasource_palettes(root)
    worksheets = [_parse_worksheet(ws, shown, palettes) for ws in root.findall("./worksheets/worksheet")]
    shared = _shared_view_filters(root)
    for ws in worksheets:
        ws.hidden = ws.name in hidden
        for flt in (f for ds in ws.datasource_names for f in shared.get(ds, [])):
            if not any(own.field.field == flt.field.field for own in ws.filters):
                ws.filters.append(flt)
    dashboards = [_parse_dashboard(db, shown) for db in root.findall("./dashboards/dashboard")]

    return TableauWorkbook(
        source_name=loaded.source_name,
        datasources=datasources,
        parameters=parameters,
        worksheets=worksheets,
        dashboards=dashboards,
    )


def _unique_calculation_names(datasources: list[TableauDatasource]) -> None:
    """Give a calculation whose caption another datasource's calculation already has the
    datasource's name ("1 (BrownAsset Extract)"). Calculations become measures, whose names are
    unique in the whole model; two datasources' "1" left one visual bound to a measure its table
    didn't have (account_management)."""

    seen: set[str] = set()
    for ds in datasources:
        # A measure can't share its name with a column of its table either (account_management:
        # a calculation "Ela?" beside the column "Ela?").
        columns = {c.display_name.casefold() for c in ds.columns}
        for calc in ds.calculated_fields:
            if calc.display_name.casefold() in seen | columns:
                base = f"{calc.display_name} ({ds.display_name})"
                calc.caption, n = base, 2
                while calc.caption.casefold() in seen | columns:
                    calc.caption, n = f"{base} {n}", n + 1
            seen.add(calc.display_name.casefold())


def _add_sheet_calculations(root: etree._Element, datasources: list[TableauDatasource]) -> None:
    """Add the calculations a worksheet declares only for itself to their datasource.

    A calculation typed straight onto a shelf (Tableau calls it unnamed, ``user:unnamed='<sheet>'``)
    is declared in that sheet's ``<datasource-dependencies>``, never in the datasource: without it,
    every shelf reference to it is unresolvable and the sheet is dropped. Its caption is often the
    formula itself, a constant ("0"), or nothing, and several sheets reuse them, so one already
    taken by another field is suffixed with the sheet's name, keeping measure names unique.
    """

    by_name = {ds.name: ds for ds in datasources}
    # Measure names are unique in the whole model, and fields resolve by name across datasources.
    taken = {f.display_name.casefold() for ds in datasources for f in [*ds.columns, *ds.calculated_fields]}
    for ws_el in root.findall("./worksheets/worksheet"):
        for dep in ws_el.findall("./table/view/datasource-dependencies"):
            ds = by_name.get(dep.get("datasource") or "")
            if ds is None:
                continue
            known = {f.name for f in [*ds.columns, *ds.calculated_fields]}
            for col_el in dep.findall("./column"):
                calc_el = col_el.find("./calculation")
                if calc_el is None or calc_el.get("formula") is None or col_el.get("name") in known:
                    continue
                calc = _parse_calculated_field(col_el, calc_el)
                if not calc.caption or calc.display_name.casefold() in taken:
                    sheet = col_el.get(f"{{{_USER_NS}}}unnamed") or ws_el.get("name") or "sheet"
                    base = f"{calc.caption or 'Calculation'} ({sheet})"
                    calc.caption, n = base, 2
                    while calc.caption.casefold() in taken:
                        calc.caption, n = f"{base} {n}", n + 1
                ds.calculated_fields.append(calc)
                known.add(calc.name)
                taken.add(calc.display_name.casefold())


def _unique_parameter_names(parameters: list[TableauParameter], datasources: list[TableauDatasource]) -> None:
    """Parameters become measures too, and sets columns, so a caption any field (or an earlier
    parameter or set) already has is suffixed "(Parameter)" / "(Set)": Desktop refuses a model
    with two measures of one name, or a measure named like a column of its table."""

    taken = {f.display_name.casefold() for ds in datasources for f in [*ds.columns, *ds.calculated_fields]}
    # Sets become columns: same rule, suffixed "(Set)".
    named = [(p, "Parameter") for p in parameters] + [(s, "Set") for ds in datasources for s in ds.sets]
    for field, kind in named:
        if field.display_name.casefold() in taken:
            base = f"{field.display_name} ({kind})"
            field.caption, n = base, 2
            while field.caption.casefold() in taken:
                field.caption, n = f"{base} {n}", n + 1
        taken.add(field.display_name.casefold())


# Tableau functions that aggregate rows, or compute across the marks of a view (table
# calculations): a calculation using one has a value per mark, not per row.
_AGGREGATE_CALL = re.compile(
    r"\b(SUM|AVG|COUNTD?|ATTR|MEDIAN|STDEVP?|VARP?|PERCENTILE|CORR|COVARP?|COLLECT|"
    r"WINDOW_\w+|RUNNING_\w+|INDEX|RANK\w*|FIRST|LAST|LOOKUP|TOTAL|SIZE|PREVIOUS_VALUE|SCRIPT_\w+)\s*\(",
    re.IGNORECASE,
)
_MIN_MAX_CALL = re.compile(r"\b(MIN|MAX)\s*\(", re.IGNORECASE)
_DEPENDENT_LOD = re.compile(r"\{\s*(INCLUDE|EXCLUDE)\b", re.IGNORECASE)
# Field names (kept: they may hold quotes, "[Customer's Name]"), then comments and string
# literals (blanked: they may hold function names).
_FORMULA_TOKENS = re.compile(r"\[[^\]]*\]|//[^\n]*|\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'")


def _code_only(formula: str) -> str:
    return _FORMULA_TOKENS.sub(lambda m: m.group() if m.group().startswith("[") else "''", formula)


def _classify_row_level(datasources: list[TableauDatasource]) -> None:
    """Mark each calculation that has one value per row of the data (``calc.row_level``).

    Tableau decides this from the formula: no aggregate or table-calculation function (outside
    a FIXED LOD, whose value is per row), no INCLUDE/EXCLUDE LOD (they depend on the view), and
    no calculation used that is itself aggregate. Such a calculation is a dimension or a value
    Tableau aggregates on the shelf (``SUM([Is Won])``): in Power BI a calculated column, which,
    unlike a measure, can be an axis, legend, slicer or filter and can be aggregated.

    A formula's references resolve in its own datasource, and copied datasources keep the same
    internal names (account_management: "OEM?" is ``[Calculation_1160…]`` in two of them), so
    each datasource is classified on its own."""

    for ds in datasources:
        _classify_datasource_row_level(ds)


def _classify_datasource_row_level(ds: TableauDatasource) -> None:
    calcs = {strip_brackets(c.name): c for c in ds.calculated_fields}
    verdict: dict[str, bool] = {}

    def row_level(name: str, visiting: frozenset[str]) -> bool:
        if name in verdict:
            return verdict[name]
        formula = _code_only(calcs[name].formula)
        # Field names are masked for the function search: "[Sum of Sales]" isn't a call.
        code = re.sub(r"\[[^\]]*\]", "[]", formula)
        own = not (_DEPENDENT_LOD.search(code) or _aggregates(_strip_fixed_lods(code)))
        used = {r for r in re.findall(r"\[([^\]]+)\]", formula) if r in calcs and r != name and r not in visiting}
        result = own and all(row_level(r, visiting | {name}) for r in used)
        verdict[name] = result
        return result

    for name, calc in calcs.items():
        calc.row_level = row_level(name, frozenset())


def _strip_fixed_lods(formula: str) -> str:
    """The formula with each ``{...}`` LOD (FIXED, or none named: per row) replaced by a value;
    INCLUDE/EXCLUDE are caught before this is called."""

    while (inner := re.search(r"\{[^{}]*\}", formula)) is not None:
        formula = formula[: inner.start()] + "0" + formula[inner.end():]
    return formula


def _aggregates(formula: str) -> bool:
    """True if the formula calls an aggregate or table calculation. ``MIN``/``MAX`` aggregate
    with one argument and compare values with two (``MAX([a], [b])``, row-level)."""

    if _AGGREGATE_CALL.search(formula):
        return True
    for call in _MIN_MAX_CALL.finditer(formula):
        depth, i = 1, call.end()
        while i < len(formula) and depth:
            ch = formula[i]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "," and depth == 1:
                break
            i += 1
        else:
            return True  # no top-level comma before the closing parenthesis: one argument
    return False


def _hidden_sheets(root: etree._Element) -> set[str]:
    """Sheets hidden in Tableau. The flag is on the sheet's window, not the sheet itself:
    ``<windows><window class='worksheet' hidden='true' name='Sales by Category'>``."""

    return {
        w.get("name") or ""
        for w in root.findall("./windows/window")
        if (w.get("hidden") or "").lower() == "true"
    }


def _is_parameters_datasource(ds_el: etree._Element) -> bool:
    return ds_el.get("name") == _PARAMETERS_DATASOURCE


def _parse_datasource(ds_el: etree._Element) -> TableauDatasource:
    name = ds_el.get("name") or "datasource"
    caption = ds_el.get("caption")

    connections = _parse_connections(ds_el)
    relations, joins = _parse_relations(ds_el)
    logical_tables = {r.name for r in relations}

    overrides, calculated = _parse_column_overrides(ds_el)
    # A group of a duplicated field (a calculation that is just [Age]) groups that column.
    copies = {c.name: m.group(1) for c in calculated if (m := re.fullmatch(r"\s*(\[[^\[\]]+\])\s*", c.formula))}
    for column in overrides.values():
        if column.group_of in copies:
            column.group_of = copies[column.group_of]
    columns, column_origins = _build_columns(ds_el, logical_tables, overrides)
    joins.extend(_parse_logical_relationships(ds_el, column_origins))

    return TableauDatasource(
        name=name,
        caption=caption,
        connections=connections,
        columns=columns,
        calculated_fields=calculated,
        relations=relations,
        joins=joins,
        column_origins=column_origins,
        extract=_parse_extract(ds_el),
        sets=_parse_sets(ds_el),
    )


def _parse_sets(ds_el: etree._Element) -> list[TableauSet]:
    """The datasource's sets (``<group>`` elements built as filters). Groups Tableau makes for
    dashboard actions combine several fields (``crossjoin``) and aren't sets; they, and any
    rule not read yet, are left out."""

    sets: list[TableauSet] = []
    for group in ds_el.findall("./group"):
        root = group.find("./groupfilter")
        if root is None or not group.get("name"):
            continue
        if root.get("function") == "empty-level" and root.get("member"):
            # A set action's target, saved with nothing selected.
            rule = TableauFilter(field=TableauFieldRef(field=strip_brackets(root.get("member") or "")), kind="include")
        else:
            level = next((g.get("level") for g in root.iter("groupfilter") if g.get("level")), None)
            rule = _categorical_filter(TableauFieldRef(field=strip_brackets(level)), root) if level else None
        if rule is not None:
            sets.append(TableauSet(name=group.get("name") or "", caption=group.get("caption"), rule=rule))
    return sets


def _parse_connections(ds_el: etree._Element) -> list[TableauConnection]:
    connections: list[TableauConnection] = []
    # Named connections live under <connection><named-connections>; older workbooks put the
    # connection attributes directly on a <connection> element.
    for named in ds_el.iter("named-connection"):
        conn_el = named.find("./connection")
        if conn_el is None or not conn_el.get("class"):
            continue
        connections.append(_build_connection(conn_el, name=named.get("name")))

    if connections:
        return connections

    # Fallback: a bare <connection> carrying the class directly (older single-source workbooks).
    for conn_el in ds_el.iter("connection"):
        cls = conn_el.get("class")
        if not cls or cls == "federated":
            continue
        connections.append(_build_connection(conn_el, name=conn_el.get("name")))
    return connections


def _build_connection(conn_el: etree._Element, name: str | None) -> TableauConnection:
    return TableauConnection(
        cls=conn_el.get("class") or "",
        name=name,
        server=conn_el.get("server"),
        dbname=conn_el.get("dbname"),
        schema=conn_el.get("schema"),
        filename=conn_el.get("filename"),
        directory=conn_el.get("directory"),
        username=conn_el.get("username"),
    )


def _parse_relations(
    ds_el: etree._Element,
) -> tuple[list[TableauRelation], list[TableauJoin]]:
    relations: dict[str, TableauRelation] = {}
    joins: list[TableauJoin] = []
    for rel_el in ds_el.findall("./connection/relation"):
        _walk_relation(rel_el, relations, joins)
    if not relations:
        # A datasource that *is* an extract (no other source) has only '[Extract]' relations.
        for rel_el in ds_el.findall("./connection/relation"):
            _walk_relation(rel_el, relations, joins, keep_extract=True)
    return list(relations.values()), joins


def _parse_extract(ds_el: etree._Element) -> TableauExtract | None:
    """The datasource's Hyper extract: from an enabled ``<extract>`` element, or from the
    datasource's own connection when it connects to a ``.hyper`` file directly."""

    extract_el = ds_el.find("./extract")
    if extract_el is not None and extract_el.get("enabled", "true") != "false":
        conn = extract_el.find("./connection")
        if conn is not None and conn.get("class") == "hyper" and conn.get("dbname"):
            return TableauExtract(path=conn.get("dbname"), tables=_extract_tables(extract_el))
    for named in ds_el.iter("named-connection"):
        conn = named.find("./connection")
        if conn is not None and conn.get("class") == "hyper" and conn.get("dbname"):
            tables = [t for rel in ds_el.findall(".//relation") if rel.get("connection") == named.get("name")
                      for t in [_extract_table(rel.get("table"))] if t]
            return TableauExtract(path=conn.get("dbname"), tables=list(dict.fromkeys(tables)))
    return None


def _extract_tables(el: etree._Element) -> list[str]:
    return list(dict.fromkeys(t for rel in el.iter("relation") if (t := _extract_table(rel.get("table")))))


def _extract_table(table: str | None) -> str | None:
    """'[Extract].[Orders_ECFC…]' -> 'Orders_ECFC…'; None for a table outside the Extract schema."""

    if not table or not table.startswith("[Extract]."):
        return None
    return strip_brackets(table.split(".", 1)[1])


def _walk_relation(
    rel_el: etree._Element,
    relations: dict[str, TableauRelation],
    joins: list[TableauJoin],
    keep_extract: bool = False,
) -> None:
    rel_type = rel_el.get("type")
    if rel_type == "join":
        joins.extend(_parse_join_clauses(rel_el))
        for child in rel_el.findall("./relation"):
            _walk_relation(child, relations, joins, keep_extract)
    elif rel_type == "collection":
        # A logical-model container that simply groups table relations.
        for child in rel_el.findall("./relation"):
            _walk_relation(child, relations, joins, keep_extract)
    elif rel_el.get("name"):
        table = rel_el.get("table")
        # Skip the shadow extract copies ('[Extract].[Orders_<guid>]') of logical tables, unless
        # the extract is all the datasource has.
        if table and table.startswith("[Extract]") and not keep_extract:
            return
        name = rel_el.get("name") or ""
        relations.setdefault(
            name,
            TableauRelation(
                name=name,
                table=table,
                connection_name=rel_el.get("connection"),
            ),
        )


def _parse_join_clauses(join_el: etree._Element) -> list[TableauJoin]:
    join_type = join_el.get("join") or "inner"
    joins: list[TableauJoin] = []
    for eq in join_el.findall("./clause/expression[@op='=']"):
        operands = eq.findall("./expression")
        if len(operands) != 2:
            continue
        left = _split_qualified(operands[0].get("op"))
        right = _split_qualified(operands[1].get("op"))
        if left and right:
            joins.append(
                TableauJoin(
                    left_table=left[0],
                    left_column=left[1],
                    right_table=right[0],
                    right_column=right[1],
                    join_type=join_type,
                )
            )
    return joins


def _parse_column_origins(ds_el: etree._Element) -> dict[str, ColumnOrigin]:
    origins: dict[str, ColumnOrigin] = {}
    for map_el in ds_el.findall("./connection/cols/map"):
        key = map_el.get("key")
        value = map_el.get("value")
        parsed = _split_qualified(value)
        if key and parsed:
            origins[key] = ColumnOrigin(table=parsed[0], source_column=parsed[1])
    return origins


def _parse_column_overrides(
    ds_el: etree._Element,
) -> tuple[dict[str, TableauColumn], list[TableauCalculatedField]]:
    """Parse datasource-level <column> elements: field overrides and calculated fields.

    Tableau only emits a <column> for a field that has an override (caption, role, aggregation)
    or a calculation; the full physical column list comes from <metadata-records>.
    """

    overrides: dict[str, TableauColumn] = {}
    calculated: list[TableauCalculatedField] = []
    for col_el in ds_el.findall("./column"):
        calc_el = col_el.find("./calculation")
        if calc_el is not None and calc_el.get("formula") is not None:
            calculated.append(_parse_calculated_field(col_el, calc_el))
        elif col_el.get("name"):
            column = _parse_column(col_el)
            if calc_el is not None and calc_el.get("class") == "categorical-bin" and calc_el.get("column"):
                column.group_of = calc_el.get("column")
                column.bins = [
                    TableauBin(label=_member(b.get("value")), members=[_member(v.text) for v in b.findall("./value")])
                    for b in calc_el.findall("./bin")
                ]
            overrides[col_el.get("name") or ""] = column
    return overrides, calculated


def _build_columns(
    ds_el: etree._Element,
    logical_tables: set[str],
    overrides: dict[str, TableauColumn],
) -> tuple[list[TableauColumn], dict[str, ColumnOrigin]]:
    """Build the full physical column set, preferring <metadata-records> over <column>.

    Falls back to <column> elements + the <cols> map when no metadata is present (as in simple
    single-source workbooks).
    """

    metadata = _parse_metadata_columns(ds_el, logical_tables)
    if not metadata:
        return list(overrides.values()), _parse_column_origins(ds_el)

    columns: list[TableauColumn] = []
    origins: dict[str, ColumnOrigin] = {}
    seen: set[tuple[str, str]] = set()
    for local, dtype, table, remote in metadata:
        if (table, local) in seen:
            continue
        seen.add((table, local))
        override = overrides.get(local)
        columns.append(_merge_column(local, dtype, override))
        origins[local] = ColumnOrigin(table=table, source_column=remote)
    # A group isn't a physical column: it lives beside the column it groups, in the same table.
    for name, column in overrides.items():
        if column.group_of and column.group_of in origins and name not in origins:
            columns.append(column)
            origins[name] = ColumnOrigin(table=origins[column.group_of].table, source_column="")
    return columns, origins


def _merge_column(
    local: str, dtype: str, override: TableauColumn | None
) -> TableauColumn:
    if override is not None:
        return override
    tableau_type = _map_datatype(dtype)
    role = (
        TableauRole.MEASURE
        if tableau_type in {TableauDataType.INTEGER, TableauDataType.REAL}
        else TableauRole.DIMENSION
    )
    return TableauColumn(name=local, datatype=tableau_type, role=role)


def _parse_metadata_columns(
    ds_el: etree._Element, logical_tables: set[str]
) -> list[tuple[str, str, str, str]]:
    """Return (local_name, datatype, table, source_column) for each real physical column."""

    out: list[tuple[str, str, str, str]] = []
    for rec in ds_el.findall('.//metadata-record[@class="column"]'):
        parent = strip_brackets(rec.findtext("parent-name") or "")
        if parent not in logical_tables:
            continue
        local = rec.findtext("local-name") or ""
        if not local:
            continue
        dtype = rec.findtext("local-type") or ""
        remote = rec.findtext("remote-name") or strip_brackets(local)
        out.append((local, dtype, parent, remote))
    return out


def _parse_logical_relationships(
    ds_el: etree._Element, origins: dict[str, ColumnOrigin]
) -> list[TableauJoin]:
    """Parse Tableau's logical model relationships (<relationships>) into joins."""

    col_to_table = {raw: origin.table for raw, origin in origins.items()}
    joins: list[TableauJoin] = []
    for rel in ds_el.findall(".//relationships/relationship"):
        eq = rel.find('./expression[@op="="]')
        if eq is None:
            continue
        operands = eq.findall("./expression")
        if len(operands) != 2:
            continue
        left_ref, right_ref = operands[0].get("op"), operands[1].get("op")
        left_table = col_to_table.get(left_ref) or _endpoint_table(rel, "first-end-point")
        right_table = col_to_table.get(right_ref) or _endpoint_table(rel, "second-end-point")
        if left_table and right_table and left_table != right_table:
            joins.append(
                TableauJoin(
                    left_table=left_table,
                    left_column=strip_brackets(left_ref or ""),
                    right_table=right_table,
                    right_column=strip_brackets(right_ref or ""),
                    join_type="relationship",
                )
            )
    return joins


def _endpoint_table(rel_el: etree._Element, tag: str) -> str | None:
    end = rel_el.find("./" + tag)
    if end is None:
        return None
    return _strip_extract_guid(end.get("object-id") or "")


def _strip_extract_guid(name: str) -> str:
    """'Orders_4666C054...B95' (a 32-hex extract suffix) -> 'Orders'."""

    match = re.match(r"^(.*)_[0-9A-Fa-f]{32}$", name)
    return match.group(1) if match else name


def _split_qualified(ref: str | None) -> tuple[str, str] | None:
    """Split a '[Table].[Column]' reference into ('Table', 'Column')."""

    if not ref or "].[" not in ref:
        return None
    table_part, _, col_part = ref.partition("].[")
    return strip_brackets(table_part + "]"), strip_brackets("[" + col_part)


def _parse_column(col_el: etree._Element) -> TableauColumn:
    return TableauColumn(
        name=col_el.get("name") or "",
        caption=col_el.get("caption"),
        datatype=_map_datatype(col_el.get("datatype")),
        role=_map_role(col_el.get("role")),
        aggregation=col_el.get("aggregation") or col_el.get("default-aggregation"),
        hidden=col_el.get("hidden") == "true",
        default_format=col_el.get("default-format"),
    )


def _parse_calculated_field(
    col_el: etree._Element, calc_el: etree._Element
) -> TableauCalculatedField:
    formula = calc_el.get("formula") or ""
    return TableauCalculatedField(
        name=col_el.get("name") or "",
        caption=col_el.get("caption"),
        formula=formula,
        datatype=_map_datatype(col_el.get("datatype")),
        role=_map_role(col_el.get("role")),
        aggregation=col_el.get("aggregation") or col_el.get("default-aggregation"),
        default_format=col_el.get("default-format"),
        is_lod=bool(_LOD_PATTERN.search(formula)),
    )


def _parse_parameters(ds_el: etree._Element) -> list[TableauParameter]:
    params: list[TableauParameter] = []
    for col_el in ds_el.findall("./column"):
        allowable = [
            m.get("value")
            for m in col_el.findall("./members/member")
            if m.get("value") is not None
        ]
        params.append(
            TableauParameter(
                # Formulas reference "[Parameters].[X]"; some workbooks name the column that way.
                name=(col_el.get("name") or "").removeprefix(f"[{_PARAMETERS_DATASOURCE}]."),
                caption=col_el.get("caption"),
                datatype=_map_datatype(col_el.get("datatype")),
                current_value=col_el.get("value"),
                allowable_values=[a for a in allowable if a is not None],
            )
        )
    return params


_DATE_LITERAL = re.compile(r"#(\d{4})-(\d{2})-(\d{2})(?:[ T][\d:.]+)?#")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _parameter_texts(root: etree._Element) -> dict[str, str]:
    """What a title or text object shows for each parameter it inserts: ``<[Parameters].[X]>`` ->
    the parameter's current value as Tableau displays it (its alias, a string without quotes).
    Tableau writes a date in the viewer's format; a migrated text can't follow the viewer, so a
    date is written unambiguously ("17 Dec 2023")."""

    shown: dict[str, str] = {}
    for ds_el in root.findall("./datasources/datasource"):
        if not _is_parameters_datasource(ds_el):
            continue
        for col_el in ds_el.findall("./column"):
            value = col_el.get("value")
            name = (col_el.get("name") or "").removeprefix(f"[{_PARAMETERS_DATASOURCE}].")
            if value is None or not name:
                continue
            aliases = {a.get("key"): a.get("value") for a in col_el.iterfind("./aliases/alias")}
            aliases |= {m.get("value"): m.get("alias") for m in col_el.iterfind("./members/member") if m.get("alias")}
            if aliases.get(value):
                text = aliases[value]
            elif date := _DATE_LITERAL.fullmatch(value):
                year, month, day = date.groups()
                text = f"{int(day)} {_MONTHS[int(month) - 1]} {year}"
            elif len(value) >= 2 and value[0] == value[-1] == '"':
                text = value[1:-1].replace('""', '"')
            elif col_el.get("datatype") in ("real", "integer") and _NUMBER.fullmatch(value):
                number = float(value)
                text = f"{number:,.0f}" if number.is_integer() else f"{number:,}"
            else:
                text = value.capitalize() if value in ("true", "false") else value
            shown[f"<[{_PARAMETERS_DATASOURCE}].{name}>"] = text
    return shown


def _show_parameters(text: str, shown: dict[str, str]) -> str:
    return _PARAMETER_INSERT.sub(lambda m: shown.get(m.group(0), m.group(0)), text) if shown else text


def _run_texts(runs: list[etree._Element], shown: dict[str, str]) -> list[str]:
    """Each run's text with the parameters it inserts shown. Tableau often writes an insert as
    three runs, ``<``, ``[Parameters].[X]`` and ``>``: the middle run takes the value."""

    texts = [run.text or "" for run in runs]
    for i in range(1, len(texts) - 1):
        key = f"<{texts[i]}>"
        if key in shown and texts[i - 1].endswith("<") and texts[i + 1].startswith(">"):
            texts[i - 1], texts[i], texts[i + 1] = texts[i - 1][:-1], shown[key], texts[i + 1][1:]
    return [_show_parameters(text, shown) for text in texts]


_PARAMETER_INSERT = re.compile(rf"<\[{_PARAMETERS_DATASOURCE}\]\.\[[^<>]*\]>")


def _parse_worksheet(
    ws_el: etree._Element,
    shown: dict[str, str] | None = None,
    palettes: dict[str, dict[str, str]] | None = None,
) -> TableauWorksheet:
    ds_names = [
        ds.get("name")
        for ds in ws_el.findall("./table/view/datasources/datasource")
        if ds.get("name")
    ]
    mark = ws_el.find(".//mark")
    mark_class = (mark.get("class") if mark is not None else None) or "Automatic"

    rows_text, cols_text = ws_el.findtext(".//rows") or "", ws_el.findtext(".//cols") or ""
    rows = _parse_shelf(rows_text)
    cols = _parse_shelf(cols_text)
    # Measure Values on a shelf ("[ds].[Multiple Values]"): its own axis, not a field ref.
    measure_values_on = [s for s, text in (("rows", rows_text), ("cols", cols_text)) if "[Multiple Values]" in text]
    # A palette set on the sheet itself, else the datasource's for the field.
    palettes = {**(palettes or {}), **{
        enc.get("field") or "": colours
        for enc in ws_el.iterfind("./table/style/style-rule[@element='mark']/encoding[@attr='color']")
        if (colours := _palette_colours(enc))
    }}
    encodings = [
        TableauEncoding(kind=kind, field=ref, palette=palettes.get(enc.get("column") or "", {}) if kind == "color" else {})
        for enc in ws_el.findall(".//encodings/*")
        if (ref := _parse_field_ref(enc.get("column"))) is not None and (kind := etree.QName(enc).localname)
    ]
    # Coloured by Measure Names: the palette's values are the measures themselves ("[ds].[sum:X:qk]").
    measure_colors = next((
        [(ref, colour) for value, colour in palettes[column].items()
         if (ref := _parse_field_ref(value.strip('"'))) is not None]
        for enc in ws_el.iterfind(".//encodings/color")
        if (column := enc.get("column") or "").endswith("[:Measure Names]") and column in palettes
    ), [])

    name = ws_el.get("name") or ""
    title, title_fields = _parse_title(ws_el, name, shown or {})
    return TableauWorksheet(
        name=name,
        datasource_names=[n for n in ds_names if n is not None],
        mark_class=mark_class,
        rows=rows,
        cols=cols,
        encodings=encodings,
        measure_names=_parse_measure_names(ws_el),
        measure_values_on=measure_values_on,
        measure_colors=measure_colors,
        table_calcs=_parse_table_calcs(ws_el),
        dual_axes=_parse_dual_axes(ws_el),
        axis_marks=_parse_axis_marks(ws_el),
        label=_parse_label(ws_el),
        is_map=_is_map_worksheet(ws_el),
        size_bar=next((ref for enc in ws_el.iterfind(".//style-rule[@element='mark']/encoding[@attr='size-bar']")
                       if (ref := _parse_field_ref(enc.get("field"))) is not None), None),
        title=title,
        title_fields=title_fields,
        tooltip_sheets=_parse_tooltip_sheets(ws_el),
        sorts=_parse_sorts(ws_el),
        filters=_parse_filters(ws_el),
    )


def _palette_colours(enc_el: etree._Element) -> dict[str, str]:
    """A colour encoding's palette map: ``<map to='#78bd38'><bucket>"Above SLA"</bucket></map>``
    -> {'"Above SLA"': '#78bd38'}. A continuous (interpolated) colour has no buckets: {}."""

    return {
        bucket.text: colour
        for m in enc_el.iterfind("./map") if (colour := m.get("to"))
        for bucket in m.iterfind("./bucket") if bucket.text
    }


def _datasource_palettes(root: etree._Element) -> dict[str, dict[str, str]]:
    """The palette maps a datasource keeps for its fields (every sheet colouring by the field uses
    them), by column as an encoding names it: ``[ds].[none:Sentiment:nk]``."""

    palettes: dict[str, dict[str, str]] = {}
    for ds_el in root.iterfind("./datasources/datasource"):
        for enc in ds_el.iterfind("./style/style-rule[@element='mark']/encoding[@attr='color']"):
            field = enc.get("field") or ""
            if "\n" not in field and (colours := _palette_colours(enc)):
                palettes[f"[{ds_el.get('name') or ''}].{field}"] = colours
    return palettes


def _parse_dual_axes(ws_el: etree._Element) -> dict[str, list[str]]:
    """The measures on a dual axis: an axis style ``<encoding attr='space' fold='true'
    scope='cols' field='[ds].[sum:Profit:qk]'/>`` folds that field's axis onto the one before."""

    folded: dict[str, list[str]] = {}
    for enc in ws_el.iterfind(".//style-rule[@element='axis']/encoding[@attr='space']"):
        if enc.get("fold") == "true" and (ref := _parse_field_ref(enc.get("field"))) is not None:
            folded.setdefault(enc.get("scope") or "", []).append(ref.raw)
    return folded


_LABEL_INSERT = re.compile(r"<(\[[^<>]+\]\.\[[^<>]+\])>")


def _parse_label(ws_el: etree._Element) -> list[list[str | TableauFieldRef]]:
    """The first pane's customized label, line by line, as static text and field refs. The runs
    are joined first: an insert may span three runs (``<``, ``[ds].[field]``, ``>``). Tableau's
    paragraph marks are dropped; blank lines too. [] when a line inserts a field not read."""

    label = ws_el.find("./table/panes/pane/customized-label")
    if label is None:
        return []
    text = _PARAGRAPH_MARK.sub("", "".join(run.text or "" for run in label.iterfind("./formatted-text/run")))
    lines: list[list[str | TableauFieldRef]] = []
    for line in text.split("\n"):
        parts: list[str | TableauFieldRef] = []
        last = 0
        for m in _LABEL_INSERT.finditer(line):
            if m.start() > last:
                parts.append(line[last:m.start()])
            ref = _parse_field_ref(m.group(1))
            if ref is None:
                return []
            parts.append(ref)
            last = m.end()
        if last < len(line):
            parts.append(line[last:])
        if any(not isinstance(p, str) or p.strip() for p in parts):
            lines.append(parts)
    return lines


def _parse_axis_marks(ws_el: etree._Element) -> dict[str, str]:
    """Each measure pane's mark: ``<pane y-axis-name='[ds].[sum:Profit:qk]'><mark class='Bar'/>``."""

    marks: dict[str, str] = {}
    for pane in ws_el.iterfind("./table/panes/pane"):
        mark = pane.find("./mark")
        axis = _parse_field_ref(pane.get("y-axis-name") or pane.get("x-axis-name"))
        if mark is not None and axis is not None and mark.get("class"):
            marks.setdefault(axis.raw, mark.get("class") or "")
    return marks


def _parse_filters(ws_el: etree._Element) -> list[TableauFilter]:
    """The worksheet's filters that change what it shows: member lists to keep or leave out,
    Top/Bottom N, and ranges of values. A filter keeping every member, a dashboard action's filter
    (the viewer's selection, not the author's) and forms not read yet (conditions, sets) are left
    out, and so is a relative-date filter without an anchor (it moves with today's date)."""

    filters: list[TableauFilter] = []
    for flt in ws_el.findall("./table/view/filter"):
        root = flt.find("./groupfilter")
        ref = _parse_field_ref(flt.get("column"))
        if flt.get("class") == "relative-date" and ref is not None:
            dated = _relative_date_filter(ref, flt)
            if dated is not None:
                filters.append(dated)
            continue
        if flt.get("class") == "quantitative" and ref is not None:
            quantitative = _quantitative_filter(ref, flt)
            if quantitative is not None:
                filters.append(quantitative)
            continue
        if flt.get("class") != "categorical" or root is None or ref is None:
            continue
        if any(g.get(f"{{{_USER_NS}}}ui-action-filter") for g in flt.iter("groupfilter")):
            continue
        parsed = _categorical_filter(ref, root)
        if parsed is not None:
            filters.append(parsed)
    return filters


def _shared_view_filters(root: etree._Element) -> dict[str, list[TableauFilter]]:
    """Filters applied to every sheet using a datasource, by datasource (``<shared-views>``).

    A filter set to "all using this data source" or "all using related data sources" lives there,
    not in the sheets (account_management: every datasource filtered to one parent account, the
    profile the dashboard shows). Across datasources, ``<target field=...>`` names the filtered
    field in the shared view's own datasource."""

    shared: dict[str, list[TableauFilter]] = {}
    for view in root.iterfind("./shared-views/shared-view"):
        for flt in view.iterfind("./filter"):
            if any(g.get(f"{{{_USER_NS}}}ui-action-filter") for g in flt.iter("groupfilter")):
                continue
            group = flt.find("./groupfilter")
            target = flt.find("./target")
            ref = _parse_field_ref(target.get("field") if target is not None else flt.get("column"))
            parsed = None
            if ref is not None and flt.get("class") == "quantitative":
                parsed = _quantitative_filter(ref, flt)
            elif ref is not None and flt.get("class") == "categorical" and group is not None:
                parsed = _categorical_filter(ref, group)
            if parsed is not None:
                shared.setdefault(view.get("name") or "", []).append(parsed)
    return shared


def _categorical_filter(ref: TableauFieldRef, root: etree._Element) -> TableauFilter | None:
    function = root.get("function")
    children = root.findall("./groupfilter")
    if function == "member":
        return TableauFilter(field=ref, kind="include", members=[_member(root.get("member"))])
    if function == "range" and root.get("from") is not None and root.get("to") is not None:
        # A run of members ticked in a row: from .. to in the field's order, both kept (sales_forecast
        # stages "Decide" .. "Select", superstore_analysis years 2013 .. 2016). A null is outside.
        return TableauFilter(field=ref, kind="between", members=[root.get("from"), root.get("to")])
    if function == "union" and children and all(c.get("function") == "member" for c in children):
        return TableauFilter(field=ref, kind="include", members=[_member(c.get("member")) for c in children])
    if (function == "except" and len(children) >= 2 and children[0].get("function") == "level-members"
            and all(c.get("function") == "member" for c in children[1:])):
        return TableauFilter(field=ref, kind="exclude", members=[_member(c.get("member")) for c in children[1:]])
    if function == "end" and root.get("count", "").isdigit():
        order = root.find("./groupfilter[@function='order']")
        ranked = order.findall("./groupfilter") if order is not None else []
        if order is None or not order.get("expression") or [c.get("function") for c in ranked] != ["level-members"]:
            return None  # ranks a subset, or by something other than an expression
        descending = (order.get("direction") or "DESC").upper() == "DESC"
        top = (root.get("end") or "top") == "top"
        return TableauFilter(field=ref, kind="top" if top == descending else "bottom",
                             count=int(root.get("count") or 0), by=order.get("expression"))
    return None


def _quantitative_filter(ref: TableauFieldRef, flt: etree._Element) -> TableauFilter | None:
    """A filter on a continuous field (``included-values``): a range from ``<min>`` to ``<max>``,
    one of them missing when that side is open (Book1 keeps profit ratios between -0.3285 and
    0.3698), or only nulls, or no nulls. ``all`` filters nothing."""

    included = flt.get("included-values") or ""
    if included in ("null", "non-null"):
        return TableauFilter(field=ref, kind="include" if included == "null" else "exclude", members=[None])
    low, high = flt.findtext("./min") or None, flt.findtext("./max") or None
    if not included.startswith("in-range") or not (low or high):
        return None
    return TableauFilter(field=ref, kind="interval", low=low, high=high, keeps_null=included != "in-range")


_PERIOD_MONTHS = {"year": 12, "quarter": 3, "month": 1}


def _relative_date_filter(ref: TableauFieldRef, flt: etree._Element) -> TableauFilter | None:
    """An anchored relative-date filter ("Last 3 years" as of 2018-08-31) as the dates it keeps.

    Tableau counts whole periods from the one holding the anchor: first-period -2 to
    last-period 0 by year is 2016-01-01 up to 2019-01-01 (left out). Without an anchor the range
    moves with today's date; it isn't read."""

    anchor = re.match(r"#(\d{4})-(\d{2})-(\d{2})", flt.get("period-anchor") or "")
    period = flt.get("period-type-v2") or flt.get("period-type") or ""
    try:
        first, last = int(flt.get("first-period") or ""), int(flt.get("last-period") or "")
    except ValueError:
        return None
    if anchor is None or first > last:
        return None
    day = date(int(anchor[1]), int(anchor[2]), int(anchor[3]))
    if period in _PERIOD_MONTHS:
        months = _PERIOD_MONTHS[period]
        start = date(day.year, (day.month - 1) // months * months + 1, 1)

        def shift(n: int) -> date:
            index = start.year * 12 + start.month - 1 + n * months
            return date(index // 12, index % 12 + 1, 1)
    elif period in ("week", "day"):
        days = 7 if period == "week" else 1
        start = day - timedelta(days=(day.isoweekday() % 7) if period == "week" else 0)  # weeks start Sunday

        def shift(n: int) -> date:
            return start + timedelta(days=n * days)
    else:
        return None
    return TableauFilter(field=ref, kind="range", low=shift(first).isoformat(), high=shift(last + 1).isoformat())


def _member(text: str | None) -> str | None:
    """A filter member as Tableau writes it: ``"East"`` (a string), ``2018``, ``true``,
    ``#2018-01-01#``; Tableau's ``%null%`` is None."""

    return None if text is None or text == "%null%" else text


_TITLE_FIELD_INSERT = re.compile(r"<(\[[^<>]*\])>")
_TITLE_PLACEHOLDER = re.compile(r"<[^<>]*>")
# Tableau marks a paragraph or line break in formatted text with "Æ" (U+00C6) before the newline
# or space, often as a run of its own; it isn't text ("Historical referenceÆ Bookings ...", a
# title of just "Æ"). A real Æ inside a word is followed by a letter and stays.
_PARAGRAPH_MARK = re.compile("Æ(?=\\s|$)")
_TOOLTIP_SHEET = re.compile(r'<Sheet name="([^"]+)"')


def _parse_title(ws_el: etree._Element, sheet_name: str,
                 shown: dict[str, str] | None = None) -> tuple[str | None, list[str]]:
    """A custom title's static text and the fields inserted into it.

    Tableau stores the title as text runs with placeholders: ``<Sheet Name>`` and parameters
    (``shown``: see :func:`_parameter_texts`) are filled in here; field inserts such as
    ``<[ds].[State/Province]>``, which show the field's current filter values, are dropped from
    the static text.
    """

    runs = ws_el.findall("./layout-options/title/formatted-text/run")
    if not runs:
        return None, []
    text = _PARAGRAPH_MARK.sub("", "".join(r.text or "" for r in runs))
    # "[ds].[State/Province]" -> "State/Province": the last bracketed segment.
    fields = [m.rsplit("[", 1)[-1].rstrip("]") for m in _TITLE_FIELD_INSERT.findall(text)]
    text = _show_parameters(text.replace("<Sheet Name>", sheet_name), shown or {})
    text = _TITLE_PLACEHOLDER.sub(" ", text)
    return " ".join(text.split()) or None, fields


def _parse_tooltip_sheets(ws_el: etree._Element) -> list[str]:
    """Sheets embedded in this sheet's tooltip (``<Sheet name="...">`` in the tooltip text)."""

    names: list[str] = []
    for tooltip in ws_el.iter("customized-tooltip"):
        for run in tooltip.iter("run"):
            names.extend(n for n in _TOOLTIP_SHEET.findall(run.text or "") if n not in names)
    return names


def _parse_sorts(ws_el: etree._Element) -> list[TableauSort]:
    """A dimension ordered by a measure, ascending or descending: a shelf sort
    (``<shelf-sort-v2>``, the toolbar's sort buttons) or a field sort (``<computed-sort>``, the
    dimension's Sort dialog "by field": medical TOP 5 MARKETS, City by SUM(Sales) descending; 31
    in the corpus, 7 workbooks)."""

    sorts: list[TableauSort] = []
    for el in ws_el.iter("shelf-sort-v2", "computed-sort"):
        dimension = _parse_field_ref(el.get("dimension-to-sort") if el.tag == "shelf-sort-v2" else el.get("column"))
        if dimension is None:
            continue
        by = el.get("measure-to-sort-by") if el.tag == "shelf-sort-v2" else el.get("using")
        direction = "desc" if (el.get("direction") or "").upper().startswith("DESC") else "asc"
        sorts.append(TableauSort(dimension=dimension, direction=direction, by=_parse_field_ref(by)))
    return sorts


def _is_map_worksheet(ws_el: etree._Element) -> bool:
    """A worksheet is geographic if it has a map source, geometry encoding, or generated lat/long."""

    if ws_el.find(".//mapsources/mapsource") is not None:
        return True
    if ws_el.find(".//encodings/geometry") is not None:
        return True
    for shelf in (ws_el.findtext(".//rows"), ws_el.findtext(".//cols")):
        if shelf and "(generated)" in shelf and ("Latitude" in shelf or "Longitude" in shelf):
            return True
    return False


def _parse_table_calcs(ws_el: etree._Element) -> list[TableCalcAddressing]:
    """How the sheet computes its table calculations: each column instance's ``<table-calc>``
    (``ordering-type`` Rows/Columns/Field/..., and ``ordering-field`` for Field)."""

    out: list[TableCalcAddressing] = []
    for inst in ws_el.iterfind("./table/view/datasource-dependencies/column-instance"):
        calc = inst.find("./table-calc")
        # "[Sales]", or qualified: "[__tableau_internal_object_id__].[Calls.csv_F115...]" (a count of
        # the table, call_center): the last bracketed name.
        named = re.search(r"\[((?:[^\]]|\]\])*)\]\s*$", inst.get("column") or "")
        column = named.group(1).replace("]]", "]") if named else ""
        if calc is None or not column or any(a.column == column for a in out):
            continue
        out.append(TableCalcAddressing(
            column=column,
            ordering=calc.get("ordering-type") or "Rows",
            field=_parse_field_ref(calc.get("ordering-field")),
        ))
    return out


def _parse_measure_names(ws_el: etree._Element) -> list[TableauFieldRef]:
    """Extract the measures listed by a ``[:Measure Names]`` filter (a Measure Values table)."""

    refs: list[TableauFieldRef] = []
    for flt in ws_el.findall(".//filter"):
        if not (flt.get("column") or "").endswith("[:Measure Names]"):
            continue
        for member_el in flt.findall(".//groupfilter[@function='member']"):
            member = (member_el.get("member") or "").strip().strip('"')
            if (ref := _parse_field_ref(member)) is not None:
                refs.append(ref)
        break
    return refs


def _parse_shelf(text: str | None) -> list[TableauFieldRef]:
    """Parse a rows/cols shelf expression into field refs, in shelf order.

    Shelves combine fields with operators: ``*`` crosses them
    (``([ds].[none:Category:nk] * [ds].[sum:Sales:qk])``), ``/`` nests them (``[ds].[Id] /
    [ds].[Name]``) and ``+`` concatenates measures into side-by-side axes. Every field counts
    whatever the operator, so each bracketed reference is read on its own.
    """

    if not text:
        return []
    refs: list[TableauFieldRef] = []
    for match in _SHELF_REF.finditer(text):
        ref = _parse_field_ref(match.group(0))
        if ref is not None:
            refs.append(ref)
    return refs


# One field on a shelf: ``[ds].[instance]`` or ``[instance]``; ``]]`` escapes a ``]`` in a name.
_SHELF_REF = re.compile(r"\[(?:[^\]]|\]\])*\](?:\.\[(?:[^\]]|\]\])*\])?")


def _parse_field_ref(ref: str | None) -> TableauFieldRef | None:
    """Parse a column-instance reference like ``[ds].[sum:Sales:qk]`` into a field ref.

    Returns None for generated/internal fields (Latitude, Measure Names, object ids, etc.).
    """

    if not ref:
        return None
    # Take the last bracketed segment (drop the datasource qualifier).
    inner = ref.rsplit(".[", 1)[-1]
    inner = strip_brackets(inner if inner.startswith("[") else "[" + inner)
    if not inner or inner.startswith((":", "__tableau", "Multiple Values")):
        return None
    if "(generated)" in inner:
        return None

    parts = inner.split(":")
    if parts[-1].isdigit():  # an instance number: several copies of one field, e.g. with different table calcs
        parts = parts[:-1]
    table_calc = None
    # pcto:sum:Sales:qk, stacked (pcdf:cum:sum:Sales:qk), or a forecast (fVal:sum:Sales:qk). Only
    # known prefixes: a field's own name may hold colons ("none:ga:channelGrouping:nk").
    while len(parts) >= 4 and (parts[0] in _TABLE_CALCS or _FORECAST.match(parts[0])):
        table_calc, parts = table_calc or parts[0], parts[1:]
    if len(parts) >= 4 and parts[-2].startswith("vt"):  # sum:Sales:vtmin:qk, a visual-total variant
        parts = [*parts[:-2], parts[-1]]
    if len(parts) >= 3:
        agg, role_code = parts[0], parts[-1]
        field = ":".join(parts[1:-1])
    else:
        agg, field, role_code = "none", inner, "nk"

    role = TableauRole.MEASURE if role_code == "qk" else TableauRole.DIMENSION
    datasource = strip_brackets(ref.rsplit(".[", 1)[0]) if ".[" in ref else None
    return TableauFieldRef(
        field=field, aggregation=agg, role=role, raw=inner, table_calc=table_calc, datasource=datasource or None,
    )


# Quick table calculations Tableau writes in front of a column instance's aggregation.
_TABLE_CALCS = {
    "pcto", "pcdf", "diff", "rsum", "ravg", "rmin", "rmax", "rcnt", "rank", "pctrank", "mavg", "msum",
    "cumsum", "cum", "pcpt",
}
# Forecast derivations: the forecast value and its prediction interval (fVal, fPIL, fPIU, ...).
_FORECAST = re.compile(r"^f[A-Z][A-Za-z]*$")


def _parse_dashboard(db_el: etree._Element, shown: dict[str, str] | None = None) -> TableauDashboard:
    zones: list[TableauDashboardZone] = []
    legends: list[str] = []
    # Only the primary layout (skip device/phone layouts under ./devicelayouts).
    primary = db_el.find("./zones")
    if primary is not None:
        for z in primary.iter("zone"):
            # Some workbooks of the same version write the zone type as ``type`` instead
            # (sales_pipeline, superstore_analysis): read as worksheets, their filter cards and
            # legends became copies of the sheet they belong to, and no slicer.
            type_v2 = z.get("type-v2") or z.get("type")
            name = z.get("name")
            # A zone the author hid (or one inside a hidden container) isn't on the dashboard as
            # viewers open it; drawn visible, it covers the zone shown in its place (hospitality).
            hidden = any(a.get("hidden-by-user") == "true" for a in [z, *z.iterancestors("zone")])
            geom = {
                "x": int(z.get("x") or 0),
                "y": int(z.get("y") or 0),
                "w": int(z.get("w") or 0),
                "h": int(z.get("h") or 0),
            }
            if type_v2 == "color" and name and not hidden and name not in legends:
                legends.append(name)
            if type_v2 == "filter":
                zones.append(
                    TableauDashboardZone(
                        kind="filter", worksheet=name, field=_parse_field_ref(z.get("param")),
                        hidden=hidden, **geom,
                    )
                )
            elif name and type_v2 is None:  # worksheet zones carry a name and no type-v2
                zones.append(TableauDashboardZone(
                    kind="worksheet", worksheet=name, hidden=hidden, show_title=z.get("show-title") != "false",
                    **geom,
                ))
            elif type_v2 == "text" and (paragraphs := _parse_text(z, shown or {})):
                zones.append(TableauDashboardZone(
                    kind="text", paragraphs=paragraphs, background=_zone_background(z), hidden=hidden, **geom,
                ))

    worksheet_names = list(
        dict.fromkeys(z.worksheet for z in zones if z.kind == "worksheet" and z.worksheet)
    )
    size = db_el.find("./size")
    return TableauDashboard(
        name=db_el.get("name") or "",
        worksheet_names=worksheet_names,
        zones=zones,
        legend_sheets=legends,
        width=_int_or_none(size.get("maxwidth")) if size is not None else None,
        height=_int_or_none(size.get("maxheight")) if size is not None else None,
    )


# Tableau's fontalignment on a text run.
_TEXT_ALIGN = {"0": "left", "1": "center", "2": "right"}


def _parse_text(zone_el: etree._Element, shown: dict[str, str] | None = None) -> list[list[TableauTextRun]]:
    """A text zone's lines of styled runs; [] when it holds no text.

    Tableau writes a line break as its own run, ``Æ`` and a newline (``<run>Æ&#10;</run>``). Its
    own fonts (Tableau Bold, Tableau Book, ...) exist only in Tableau: only their weight is kept.
    A parameter inserted in the text shows its value (``shown``: see :func:`_parameter_texts`)."""

    lines: list[list[TableauTextRun]] = [[]]
    runs = zone_el.findall("./formatted-text/run")
    for run, text in zip(runs, _run_texts(runs, shown or {}), strict=True):
        font = run.get("fontname")
        size = run.get("fontsize")
        style = {
            "bold": run.get("bold") == "true" or font in ("Tableau Bold", "Tableau Semibold"),
            "italic": run.get("italic") == "true",
            "underline": run.get("underline") == "true",
            "color": run.get("fontcolor"),
            "size": float(size) if size and size.replace(".", "", 1).isdigit() else None,
            "font": None if font is None or font.startswith("Tableau") else font,
            "align": _TEXT_ALIGN.get(run.get("fontalignment") or ""),
        }
        for i, piece in enumerate(text.replace("Æ", "").split("\n")):
            if i:
                lines.append([])
            if piece:
                lines[-1].append(TableauTextRun(text=piece, **style))
    while lines and not lines[-1]:
        lines.pop()
    return lines if any(r.text.strip() for line in lines for r in line) else []


def _zone_background(zone_el: etree._Element) -> str | None:
    """A zone's background colour, or that of the nearest container holding it that has one. A
    fully transparent colour (``#rrggbb00``) shows the container behind it."""

    for el in [zone_el, *zone_el.iterancestors("zone")]:
        fmt = el.find("./zone-style/format[@attr='background-color']")
        value = fmt.get("value") if fmt is not None else None
        if value and re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", value) and value[7:] != "00":
            return value[:7]
    return None


def _int_or_none(value: str | None) -> int | None:
    return int(value) if value and value.isdigit() else None


def _map_datatype(value: str | None) -> TableauDataType:
    try:
        return TableauDataType(value) if value else TableauDataType.UNKNOWN
    except ValueError:
        return TableauDataType.UNKNOWN


def _map_role(value: str | None) -> TableauRole:
    return TableauRole.MEASURE if value == "measure" else TableauRole.DIMENSION
