"""Tableau-side Intermediate Representation.

These models capture the structural facts parsed from a ``.twb`` XML document that are
relevant to a Power BI migration. They are intentionally lossy: only fields we know how to
map (or want to report on) are retained.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class TableauRole(str, Enum):
    """Whether a field behaves as a dimension or a measure in Tableau."""

    DIMENSION = "dimension"
    MEASURE = "measure"


class TableauDataType(str, Enum):
    """Tableau column data types as they appear in workbook XML."""

    INTEGER = "integer"
    REAL = "real"
    STRING = "string"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    UNKNOWN = "unknown"


class TableauConnection(BaseModel):
    """A physical connection inside a datasource (``<connection>`` element)."""

    cls: str = Field(description="Connection class, e.g. 'sqlserver', 'excel-direct', 'textscan'.")
    name: str | None = Field(default=None, description="Named-connection id relations refer to.")
    server: str | None = None
    dbname: str | None = None
    schema_name: str | None = Field(default=None, alias="schema")
    filename: str | None = None
    directory: str | None = None
    username: str | None = None

    model_config = {"populate_by_name": True}

    @property
    def file_path(self) -> str:
        """The path a file connection names: ``directory`` joined with ``filename``, unless the
        filename is already a full path. As saved; ``ingest/data_files.py`` finds it here."""

        filename = self.filename or ""
        directory = self.directory
        if directory and not filename.startswith(("/", "\\")) and ":" not in filename:
            sep = "/" if "/" in directory else "\\"
            return directory.rstrip("/\\") + sep + filename
        return filename


class TableauRelation(BaseModel):
    """A physical table referenced by a datasource (``<relation type='table'/'text'>``)."""

    name: str = Field(description="Relation alias used in join clauses and the <cols> map.")
    table: str | None = Field(default=None, description="Physical object id, e.g. '[dbo].[Orders]'.")
    connection_name: str | None = Field(default=None, description="Named-connection this relation uses.")


class TableauJoin(BaseModel):
    """A join clause between two relations (``<relation type='join'>``)."""

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    join_type: str = "inner"


class ColumnOrigin(BaseModel):
    """Where a logical field physically comes from, parsed from the ``<cols>`` map."""

    table: str = Field(description="Owning relation name, e.g. 'Orders'.")
    source_column: str = Field(description="Physical column name, e.g. 'Sales'.")


class TableauBin(BaseModel):
    """One group of a grouped column: its label and the members it gathers, as Tableau writes
    them (``"East"``, ``18``); None is Tableau's Null."""

    label: str | None
    members: list[str | None] = Field(default_factory=list)


class TableauColumn(BaseModel):
    """A physical or logical column exposed by a datasource."""

    name: str = Field(description="Internal Tableau name, e.g. '[Sales]'.")
    caption: str | None = Field(default=None, description="Human-friendly display name.")
    datatype: TableauDataType = TableauDataType.UNKNOWN
    role: TableauRole = TableauRole.DIMENSION
    aggregation: str | None = Field(
        default=None, description="Default aggregation, e.g. 'Sum', 'Count', 'Year'."
    )
    hidden: bool = False
    default_format: str | None = Field(
        default=None, description="Tableau's number format for the field, e.g. 'c\"$\"#,##0;(\"$\"#,##0)'."
    )
    # A group (Tableau's "categorical-bin"): members of ``group_of`` gathered under labels.
    group_of: str | None = Field(default=None, description="Internal name of the grouped column.")
    bins: list[TableauBin] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.caption or strip_brackets(self.name)


class TableauCalculatedField(BaseModel):
    """A calculated field (``<column>`` with a ``<calculation>`` child)."""

    name: str
    caption: str | None = None
    formula: str = Field(description="Raw Tableau calculation formula.")
    datatype: TableauDataType = TableauDataType.UNKNOWN
    role: TableauRole = TableauRole.MEASURE
    aggregation: str | None = None
    default_format: str | None = Field(default=None, description="Tableau's number format for the field.")
    is_lod: bool = Field(
        default=False, description="True if the formula contains an LOD expression ({FIXED/INCLUDE/EXCLUDE})."
    )
    row_level: bool = Field(
        default=False,
        description="One value per row of the data (no aggregation or table calculation, directly or "
        "through the calculations it uses; a FIXED LOD counts as row-level). Set by the parser.",
    )

    @property
    def display_name(self) -> str:
        return self.caption or strip_brackets(self.name)


class TableauParameter(BaseModel):
    """A workbook parameter."""

    name: str
    caption: str | None = None
    datatype: TableauDataType = TableauDataType.UNKNOWN
    current_value: str | None = None
    allowable_values: list[str] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.caption or strip_brackets(self.name)


class TableauExtract(BaseModel):
    """The data snapshot of a datasource: a Hyper database (``.hyper``) Tableau keeps for it.

    In a packaged workbook (``.twbx``) the file is inside the package, at ``path``; that's all the
    data a workbook downloaded from Tableau Public carries, since the source it was built from
    stays on its author's machine. A plain ``.twb`` names a file elsewhere (often a temp file).
    """

    path: str = Field(description="The .hyper file: a path inside the package, e.g. 'Data/Extracts/x.hyper'.")
    tables: list[str] = Field(
        default_factory=list,
        description="Its tables in schema 'Extract': 'Extract' for a one-table source, or one per "
        "logical table named '<table>_<32 hex>'.",
    )


class TableauDatasource(BaseModel):
    """A Tableau datasource: connections plus the fields it exposes."""

    name: str
    caption: str | None = None
    connections: list[TableauConnection] = Field(default_factory=list)
    columns: list[TableauColumn] = Field(default_factory=list)
    calculated_fields: list[TableauCalculatedField] = Field(default_factory=list)
    relations: list[TableauRelation] = Field(default_factory=list)
    joins: list[TableauJoin] = Field(default_factory=list)
    column_origins: dict[str, ColumnOrigin] = Field(
        default_factory=dict,
        description="Raw logical column name (e.g. '[Sales]') -> physical origin.",
    )
    extract: TableauExtract | None = None
    sets: list[TableauSet] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.caption or self.name


class TableauFieldRef(BaseModel):
    """A field placed on a worksheet shelf or encoding (a Tableau column-instance).

    Parsed from the internal ``[agg:Field Name:role]`` form, e.g. ``sum:Sales:qk``, which may
    also carry a table calculation in front (``pcto:sum:Sales:qk``), a visual-total suffix after
    the field (``sum:Sales:vtmin:qk``) and an instance number at the end (``usr:Calc_1:qk:7``).
    """

    field: str = Field(description="Field display name, e.g. 'Sales'.")
    aggregation: str = Field(default="none", description="Tableau agg code: none/sum/avg/cnt/...")
    role: TableauRole = TableauRole.DIMENSION
    raw: str = Field(default="", description="Original column-instance name for debugging.")
    datasource: str | None = Field(
        default=None,
        description="Internal name of the datasource the field belongs to (the ``[ds].`` qualifier); "
        "two datasources may each have a field of one name.",
    )
    table_calc: str | None = Field(
        default=None,
        description="A quick table calculation applied on top: pcto (percent of total), pcdf "
        "(percent difference), rsum (running total), rank, ... Not migrated yet.",
    )


class TableauEncoding(BaseModel):
    """A mark encoding (color, size, text, tooltip, detail, ...) bound to a field."""

    kind: str = Field(description="Encoding type: color/size/text/label/tooltip/detail/...")
    field: TableauFieldRef
    palette: dict[str, str] = Field(
        default_factory=dict,
        description="A colour encoding's colour per value, as Tableau's palette map assigns it: the value "
        "as Tableau writes it (\"East\", true, 3) -> '#rrggbb'. Empty when Tableau picks the colours.",
    )


class TableCalcAddressing(BaseModel):
    """How a sheet computes a table calculation (Tableau's "Compute using"), from the
    ``<table-calc>`` of its column instance."""

    column: str = Field(description="Internal name of the field the table calculation is (Calculation_1).")
    ordering: str = Field(
        default="Rows",
        description="Tableau ordering-type, the direction of travel: Columns (table down: along the "
        "Rows dimensions), Rows (table across: along the Columns dimensions), Field (along "
        "``field``), Pane, Table, ...",
    )
    field: TableauFieldRef | None = Field(default=None, description="The field computed along, for Field.")


class TableauSort(BaseModel):
    """A sort on a shelf: ``dimension`` ordered by ``by`` (a measure), or by itself when None."""

    dimension: TableauFieldRef
    direction: Literal["asc", "desc"] = "asc"
    by: TableauFieldRef | None = None


class TableauFilter(BaseModel):
    """A filter on a worksheet's Filters shelf that changes what it shows.

    ``include``/``exclude``: the listed members of ``field`` (``None`` is Tableau's Null).
    ``top``/``bottom``: the ``count`` members of ``field`` ranked by ``by``, a Tableau aggregate
    expression such as ``SUM([job_ads])``.
    ``range``: dates from ``low`` (included) to ``high`` (left out), ISO ``YYYY-MM-DD``.
    ``between``: the members from ``members[0]`` to ``members[1]`` in the field's order, both kept.
    ``interval``: values from ``low`` to ``high``, both kept, as Tableau writes them (``-0.33``,
    ``#2020-10-01#``); None leaves that side open. On a measure it keeps marks, not rows.
    ``keeps_null``: an interval that keeps nulls too.
    """

    field: TableauFieldRef
    kind: Literal["include", "exclude", "top", "bottom", "range", "between", "interval"]
    members: list[str | None] = Field(default_factory=list)
    count: int | None = None
    by: str | None = None
    low: str | None = None
    high: str | None = None
    keeps_null: bool = False


class TableauSet(BaseModel):
    """A set: a named subset of one field's members, which formulas test (``IF [State Set]``)
    and shelves split by (in / out). ``rule`` says which members are in, as a filter would; an
    empty ``include`` is a set filled by a dashboard's set action, saved empty."""

    name: str
    caption: str | None = None
    rule: TableauFilter

    @property
    def display_name(self) -> str:
        return self.caption or strip_brackets(self.name)


class TableauWorksheet(BaseModel):
    """A worksheet: its mark type and the fields on its shelves and encodings."""

    name: str
    datasource_names: list[str] = Field(default_factory=list)
    mark_class: str = Field(default="Automatic", description="Tableau mark type, e.g. 'Bar'.")
    rows: list[TableauFieldRef] = Field(default_factory=list)
    cols: list[TableauFieldRef] = Field(default_factory=list)
    encodings: list[TableauEncoding] = Field(default_factory=list)
    # Measures listed by a Measure Names filter (a Measure Names/Measure Values table).
    measure_names: list[TableauFieldRef] = Field(default_factory=list)
    measure_colors: list[tuple[TableauFieldRef, str]] = Field(
        default_factory=list,
        description="Coloured by Measure Names: each measure's colour from the palette, (measure, '#rrggbb').",
    )
    measure_values_on: list[str] = Field(
        default_factory=list,
        description="The shelves ('rows'/'cols') that hold Measure Values as an axis.",
    )
    table_calcs: list[TableCalcAddressing] = Field(
        default_factory=list, description="How this sheet computes the table calculations it shows."
    )
    dual_axes: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Per shelf ('rows'/'cols'), the measures drawn on a dual axis with the one "
        "before them (Tableau folds their axes), as column-instance names (TableauFieldRef.raw).",
    )
    label: list[list[str | TableauFieldRef]] = Field(
        default_factory=list,
        description="The marks' customized label, line by line: static text and the fields it "
        "inserts (<[ds].[sum:Sales:qk]>). A KPI sheet lays its numbers out this way.",
    )
    axis_marks: dict[str, str] = Field(
        default_factory=dict,
        description="The mark each measure's own pane draws, by its column-instance name "
        "(TableauFieldRef.raw): a dual axis can pair bars with a line.",
    )
    is_map: bool = Field(default=False, description="Geographic worksheet (map source/geometry).")
    size_bar: TableauFieldRef | None = Field(
        default=None,
        description="The measure a mark style sizes each mark's width by (<encoding attr='size-bar'>): "
        "sales_pipeline's Partner squares, each as wide as its share of the row.",
    )
    title: str | None = Field(
        default=None,
        description="Static text of a custom title, with <Sheet Name> filled in and field inserts "
        "removed; None when the sheet shows Tableau's default title (its name).",
    )
    title_fields: list[str] = Field(
        default_factory=list, description="Fields inserted into the title (shown as their filter values)."
    )
    tooltip_sheets: list[str] = Field(
        default_factory=list, description="Sheets embedded in this sheet's tooltip (viz in tooltip)."
    )
    sorts: list[TableauSort] = Field(default_factory=list)
    filters: list[TableauFilter] = Field(default_factory=list)
    hidden: bool = Field(
        default=False,
        description="Hidden in Tableau: no tab of its own, so viewers see it only inside the "
        "dashboards (or stories) that show it. Tableau only lets a sheet used in one be hidden.",
    )


class TableauTextRun(BaseModel):
    """A run of a dashboard text object: text in one style (``<formatted-text><run ...>``)."""

    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: str | None = Field(default=None, description="'#rrggbb'.")
    size: float | None = Field(default=None, description="Font size in points.")
    font: str | None = None
    align: str | None = Field(default=None, description="'left', 'center' or 'right'.")


# Tableau lays a dashboard out on a 100000 x 100000 grid over the dashboard's size.
DASHBOARD_GRID = 100000


class TableauDashboardZone(BaseModel):
    """One placed item on a dashboard: an embedded worksheet, a filter (slicer) card or a text
    object."""

    kind: str = Field(description="'worksheet', 'filter' or 'text'.")
    worksheet: str | None = Field(default=None, description="Embedded/target worksheet name.")
    field: TableauFieldRef | None = Field(default=None, description="Filtered field (filter zones).")
    hidden: bool = Field(
        default=False,
        description="Hidden by the author (itself or a container holding it): not shown when the "
        "dashboard opens, though a show/hide button can bring it back.",
    )
    show_title: bool = Field(
        default=True,
        description="Whether the zone shows its sheet's title (show-title='false' hides it, as most "
        "dashboard zones do: the dashboard names what each sheet shows).",
    )
    paragraphs: list[list[TableauTextRun]] = Field(
        default_factory=list, description="A text zone's text: its lines, each a list of styled runs."
    )
    background: str | None = Field(
        default=None,
        description="A text zone's background colour ('#rrggbb'): its own, or that of the container it "
        "sits in (white text on a dark band).",
    )
    # Position/size in Tableau's 100000 x 100000 dashboard grid.
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0

    @property
    def collapsed(self) -> bool:
        """Squeezed to nothing across or down (under 100 grid units): Tableau's sheet swap collapses
        the sheets not shown that way (hr_attrition's weekly, quarterly and yearly trends,
        spend_analytics' trends; 0-83 units in the corpus, the next smallest 182, then 769)."""

        return min(self.w, self.h) < DASHBOARD_GRID // 1000

    @property
    def off_dashboard(self) -> bool:
        """Wholly outside the dashboard: Tableau parks sheets there that a dashboard needs but
        doesn't show (hr_attrition's "Avg. Satisfaction Score", web_traffic's viz-in-tooltip bar)."""

        g = DASHBOARD_GRID
        return self.x >= g or self.y >= g or self.x + self.w <= 0 or self.y + self.h <= 0

    @property
    def shown(self) -> bool:
        """On the dashboard as it opens: not hidden by the author, collapsed or parked outside."""

        return not (self.hidden or self.collapsed or self.off_dashboard)


class TableauDashboard(BaseModel):
    """A dashboard: its layout zones (embedded worksheets and filter cards)."""

    name: str
    worksheet_names: list[str] = Field(default_factory=list)
    zones: list[TableauDashboardZone] = Field(default_factory=list)
    legend_sheets: list[str] = Field(
        default_factory=list,
        description="The sheets whose colour legend the dashboard shows (a zone of type 'color'); "
        "a sheet without one shows no legend there.",
    )
    width: int | None = Field(default=None, description="Width in pixels of a fixed-size dashboard.")
    height: int | None = Field(default=None, description="Height in pixels of a fixed-size dashboard.")


class TableauWorkbook(BaseModel):
    """Root of the Tableau IR."""

    source_name: str = Field(description="Original workbook file name (without extension).")
    datasources: list[TableauDatasource] = Field(default_factory=list)
    parameters: list[TableauParameter] = Field(default_factory=list)
    worksheets: list[TableauWorksheet] = Field(default_factory=list)
    dashboards: list[TableauDashboard] = Field(default_factory=list)

    def display_names(self) -> dict[str, str]:
        """Internal field name -> the name Tableau shows (and the migrated model uses), for every
        column and calculated field whose two names differ. Shelves and formulas reference
        fields by internal name (``job_ads``, ``Calculation_1862…``); users see captions ("Job
        Ads", "Profit Ratio"), and the model's columns and measures are named after those."""

        names: dict[str, str] = {}
        fields = [f for ds in self.datasources for f in [*ds.columns, *ds.calculated_fields, *ds.sets]]
        # Parameters ("[Parameters].[Parameter 4]" in formulas) become measures named after them.
        for field in [*fields, *self.parameters]:
            internal = strip_brackets(field.name)
            if field.display_name != internal:
                names.setdefault(internal, field.display_name)
        return names

    def ambiguous_names(self) -> dict[str, dict[str, str]]:
        """Internal names two datasources show differently: internal name -> {datasource name:
        shown name}. Each datasource names its own fields, so one internal name can be two fields
        (sales_summary: a "Today" calculation in Salesforce and in Quota, Quota's shown as
        "Today (Quota)"); :meth:`display_names` keeps only the first."""

        shown: dict[str, dict[str, str]] = {}
        for ds in self.datasources:
            for field in [*ds.columns, *ds.calculated_fields, *ds.sets]:
                shown.setdefault(strip_brackets(field.name), {})[ds.name] = field.display_name
        return {internal: by_ds for internal, by_ds in shown.items() if len(set(by_ds.values())) > 1}


# Tableau's per-table row count ("Orders (Count)" in the data pane) is a column of datatype 'table'
# named "<logical table>_<32 hex digits>", placed on a shelf with a count aggregation.
_TABLE_COUNT = re.compile(r"^(.*)_[0-9A-Fa-f]{32}$")
_COUNT_AGGREGATIONS = {"cnt", "cntd"}


def counted_table(ref: TableauFieldRef) -> str | None:
    """The logical table whose rows ``ref`` counts, or None when it isn't a row count."""

    match = _TABLE_COUNT.match(ref.field)
    return match.group(1) if match and ref.aggregation in _COUNT_AGGREGATIONS else None


def strip_brackets(name: str) -> str:
    """Remove the surrounding square brackets from a Tableau name ('[Sales]' -> 'Sales')."""

    return name[1:-1] if name.startswith("[") and name.endswith("]") else name


TableauDatasource.model_rebuild()  # its ``sets`` refer to TableauSet, defined after it
