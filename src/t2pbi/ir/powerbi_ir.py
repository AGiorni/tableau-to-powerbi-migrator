"""Power BI-side Intermediate Representation.

These models mirror the subset of the Tabular Object Model (TOM) that we emit as TMDL for a
Power BI semantic model. Names and enum values follow TMDL/TOM conventions so the emitter is a
near-mechanical serialization step.
"""

from __future__ import annotations

import uuid
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class PBIDataType(str, Enum):
    """TOM column data types (as written in TMDL ``dataType:``)."""

    INT64 = "int64"
    DOUBLE = "double"
    DECIMAL = "decimal"
    STRING = "string"
    BOOLEAN = "boolean"
    DATE_TIME = "dateTime"


class SummarizeBy(str, Enum):
    """Default aggregation for a column (TMDL ``summarizeBy:``)."""

    NONE = "none"
    SUM = "sum"
    COUNT = "count"
    MIN = "min"
    MAX = "max"
    AVERAGE = "average"


class Cardinality(str, Enum):
    MANY_TO_ONE = "manyToOne"
    ONE_TO_MANY = "oneToMany"
    ONE_TO_ONE = "oneToOne"
    MANY_TO_MANY = "manyToMany"


class CrossFilter(str, Enum):
    SINGLE = "oneDirection"
    BOTH = "bothDirections"


class PBIColumn(BaseModel):
    """A table column."""

    name: str
    data_type: PBIDataType
    source_column: str = Field(description="Column name in the underlying query/partition.")
    summarize_by: SummarizeBy = SummarizeBy.NONE
    is_hidden: bool = False
    format_string: str | None = None
    # A calculated column's DAX (computed in the model, not loaded: source_column is unused).
    expression: str | None = None
    # Another column of the table whose values order this one (month names by month number).
    sort_by_column: str | None = None
    description: str | None = Field(
        default=None, description="Emitted as a /// description; used for migration TODOs."
    )


class PBIMeasure(BaseModel):
    """A DAX measure."""

    name: str
    expression: str = Field(description="DAX expression body.")
    format_string: str | None = None
    display_folder: str | None = None
    is_hidden: bool = False
    description: str | None = Field(
        default=None, description="Emitted as a /// description; used for migration TODOs."
    )


class PBIPartition(BaseModel):
    """A table partition, i.e. the Power Query (M) source for the table's data."""

    name: str
    mode: str = "import"
    m_source: str = Field(description="Power Query (M) expression producing the table.")


class PBITable(BaseModel):
    """A model table."""

    name: str
    columns: list[PBIColumn] = Field(default_factory=list)
    measures: list[PBIMeasure] = Field(default_factory=list)
    partition: PBIPartition | None = None
    is_hidden: bool = False
    source_datasource: str | None = Field(
        default=None,
        description="Internal name of the Tableau datasource the table comes from: a shelf field "
        "resolves to its own datasource's table when several tables have a column of its name.",
    )


class PBIRelationship(BaseModel):
    """A relationship between two tables."""

    name: str = Field(description="A GUID-like identifier used as the TMDL object name.")
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    cardinality: Cardinality = Cardinality.MANY_TO_ONE
    cross_filter: CrossFilter = CrossFilter.SINGLE
    is_active: bool = True


class PBIModel(BaseModel):
    """Root of the Power BI IR — a single semantic model."""

    name: str
    culture: str = "en-US"
    compatibility_level: int = 1567
    tables: list[PBITable] = Field(default_factory=list)
    relationships: list[PBIRelationship] = Field(default_factory=list)


class FieldKind(str, Enum):
    """How a field is referenced in a visual's query."""

    COLUMN = "column"  # a table column used as a grouping/dimension
    MEASURE = "measure"  # a model measure
    AGGREGATION = "aggregation"  # an implicit aggregation of a raw column


class PBIFieldRef(BaseModel):
    """A single field placed in a visual field well (a query projection)."""

    entity: str = Field(description="Owning table name.")
    property: str = Field(description="Column or measure name.")
    kind: FieldKind = FieldKind.COLUMN
    # QueryAggregateFunction enum (0=Sum,1=Avg,2=Count[distinct],3=Min,4=Max,5=CountNonNull,6=Median).
    function: int | None = None


class PBIFilter(BaseModel):
    """A visual-level filter. ``values`` are PBIR literal texts (``'East'``, ``3L``, ``true``,
    ``null``) for an include/exclude list; ``count`` and ``order_by`` rank a Top N filter; a
    ``range`` keeps values from ``values[0]`` (included) to ``values[1]`` (left out), a ``between``
    from ``values[0]`` to ``values[1]``, both included, an ``at_least`` / ``at_most`` from or up to
    ``values[0]``, blanks left out."""

    field: PBIFieldRef
    kind: Literal["include", "exclude", "top", "bottom", "range", "between", "at_least", "at_most"]
    values: list[str] = Field(default_factory=list)
    count: int | None = None
    order_by: PBIFieldRef | None = None


class PBITextRun(BaseModel):
    """Text in one style, in a textbox paragraph."""

    value: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: str | None = None
    size: float | None = Field(default=None, description="Font size in points.")
    font: str | None = None


class PBIParagraph(BaseModel):
    """A line of a textbox."""

    runs: list[PBITextRun] = Field(default_factory=list)
    align: str | None = Field(default=None, description="'left', 'center' or 'right'.")


class PBIDataColor(BaseModel):
    """A colour a chart draws its data in: the data points where ``field`` (a column) equals
    ``value`` (a PBIR literal), or with no value the series of ``field`` (a measure)."""

    field: PBIFieldRef
    value: str | None = None
    color: str = Field(description="'#rrggbb'.")


class PBIVisual(BaseModel):
    """A single report visual."""

    name: str = Field(description="20-char identifier used as the visual folder/name.")
    visual_type: str = Field(description="e.g. 'clusteredColumnChart', 'tableEx', 'lineChart'.")
    title: str | None = Field(default=None, description="Visual title shown above the chart.")
    show_title: bool = Field(
        default=True,
        description="False: no title is drawn (a Tableau dashboard zone that hides its sheet's title); the "
        "title text is kept, so the visual still says which sheet it shows.",
    )
    show_legend: bool = Field(
        default=True,
        description="False: a chart with a series draws no legend (a Tableau dashboard that doesn't show "
        "the sheet's colour legend).",
    )
    x: float = 0
    y: float = 0
    z: int = 0
    width: float = 600
    height: float = 400
    tab_order: int = 0
    # Field well name (e.g. 'Category', 'Y', 'Series', 'Values') -> its projected fields.
    wells: dict[str, list[PBIFieldRef]] = Field(default_factory=dict)
    sort_field: PBIFieldRef | None = Field(default=None, description="Field to sort the visual by.")
    sort_descending: bool = True
    data_bars: bool = Field(
        default=False, description="A table or matrix whose measures are drawn as bars in their cells (a Tableau bar table)."
    )
    filters: list[PBIFilter] = Field(default_factory=list)
    hidden: bool = Field(default=False, description="On the page but hidden (a Tableau zone the author hid).")
    tooltip_page: str | None = Field(
        default=None, description="Name of the report-page tooltip shown on hover (a viz in tooltip)."
    )
    source_sheet: str | None = Field(
        default=None, description="The Tableau worksheet this visual was made from (written as a PBIR annotation)."
    )
    paragraphs: list[PBIParagraph] = Field(default_factory=list, description="A textbox's text.")
    background: str | None = Field(default=None, description="A background colour drawn behind the visual.")
    card_label: str | None = Field(default=None, description="A card's label in place of its measure's name.")
    card_reference: PBIFieldRef | None = Field(
        default=None, description="A measure a card shows as a reference label under its callout."
    )
    data_colors: list[PBIDataColor] = Field(
        default_factory=list, description="Tableau's palette colours for the series or categories drawn."
    )
    color_measure: PBIFieldRef | None = Field(
        default=None,
        description="A measure returning each data point's colour ('#rrggbb'): Tableau's colour by a "
        "calculation the chart doesn't draw (the top bar highlighted).",
    )


def new_object_name() -> str:
    """A fresh 20-hex-char name for a report page or visual (also its folder name)."""

    return uuid.uuid4().hex[:20]


class PBIReportPage(BaseModel):
    """A report page: a dashboard, a worksheet Tableau viewers can open, or a tooltip page."""

    name: str = Field(description="20-char identifier used as the page folder/name.")
    display_name: str
    visuals: list[PBIVisual] = Field(default_factory=list)
    # A report-page tooltip (Tableau's viz in tooltip) is hidden, small, and shown at actual size.
    tooltip: bool = False
    width: int = 1920
    height: int = 1080
