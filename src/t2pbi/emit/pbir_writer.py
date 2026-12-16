"""Build PBIR report JSON (pages and visuals) from the Power BI report IR.

The JSON shapes mirror a Power BI Desktop-generated report exactly (see the visualContainer
2.12.0 and page 2.1.0 schemas).
"""

from __future__ import annotations

from t2pbi.ir.powerbi_ir import (
    FieldKind,
    PBIFieldRef,
    PBIFilter,
    PBIReportPage,
    PBIVisual,
    new_object_name,
)

# Root of every Fabric/PBIR JSON schema URL the emitter writes.
SCHEMA_BASE = "https://developer.microsoft.com/json-schemas/fabric"

# QueryAggregateFunction enum -> (queryRef short name, nativeQueryRef label), per the PBIR docs.
# Function 2 is the "Count" enum (distinct count in the UI); 5 is "CountNonNull" (plain count).
_FUNC_NAMES = {
    0: ("Sum", "Sum"),
    1: ("Avg", "Average"),
    2: ("Count", "Distinct Count"),
    3: ("Min", "Min"),
    4: ("Max", "Max"),
    5: ("CountNonNull", "Count"),
    6: ("Median", "Median"),
}


# The annotation naming the Tableau sheet a visual was made from. PBIR annotations are name/value
# pairs Power BI Desktop ignores and external tools may use; this one ties a visual to its sheet
# exactly, where titles can repeat (t2pbi.fidelity.project, t2pbi.refine.report_files).
SHEET_ANNOTATION = "t2pbi.sheet"


# Map visuals whose Category holds location fields (country, state, city): there the levels are a
# drill path through one geography, not nested headers, so only the first is shown.
_MAP_VISUALS = frozenset({"azureMap", "map", "filledMap", "shapeMap"})


def build_visual_json(visual: PBIVisual) -> dict:
    # Every Category field is active: the axis is expanded to all its levels, as Tableau draws
    # nested dimensions as nested headers. With only the first active, Power BI shows the top
    # level alone and sums the rest into it (web_traffic: a constant "Showing last 12 months"
    # header over the months drew one bar instead of twelve). Desktop-verified; an
    # expansionStates entry alone changes nothing.
    expand = visual.visual_type not in _MAP_VISUALS
    query_state = {
        well: {"projections": [projection(f, active=(well == "Category" and (i == 0 or expand)))
                               for i, f in enumerate(fields)]}
        for well, fields in visual.wells.items()
    }
    # A textbox queries nothing: Desktop writes it without a query.
    query: dict | None = None if visual.visual_type == "textbox" else {"queryState": query_state}
    if visual.sort_field is not None and query is not None:
        query["sortDefinition"] = {
            "sort": [
                {
                    "field": field_expression(visual.sort_field),
                    "direction": "Descending" if visual.sort_descending else "Ascending",
                }
            ],
            "isDefaultSort": True,
        }
    return {
        "$schema": f"{SCHEMA_BASE}/item/report/definition/visualContainer/2.12.0/schema.json",
        "name": visual.name,
        "position": {
            "x": visual.x,
            "y": visual.y,
            "z": visual.z,
            "height": visual.height,
            "width": visual.width,
            "tabOrder": visual.tab_order,
        },
        "visual": _visual_body(visual, query),
        **({"filterConfig": {"filters": [filter_json(f, i) for i, f in enumerate(visual.filters)]}}
           if visual.filters else {}),
        **({"isHidden": True} if visual.hidden else {}),
        **({"annotations": [{"name": SHEET_ANNOTATION, "value": visual.source_sheet}]} if visual.source_sheet else {}),
    }


# QueryComparisonKind of each bound: 2 = GreaterThanOrEqual, 3 = LessThan, 4 = LessThanOrEqual.
_BOUNDS = {"range": (2, 3), "between": (2, 4), "at_least": (2,), "at_most": (4,)}


def filter_json(flt: PBIFilter, index: int = 0) -> dict:
    """A visual-level filter as Power BI Desktop writes it: a Categorical filter (``In``, or
    ``Not In`` to leave members out), or a TopN filter keeping the members a subquery ranks first.
    ``index`` keeps source aliases unique across the visual's filters (``f0t0``, ``f1t0``): one
    alias naming different tables in two filters reads as the wrong table to a per-file reader."""

    aliases: dict[str, str] = {}

    def source(entity: str) -> str:
        return aliases.setdefault(entity, f"f{index}t{len(aliases)}")

    def ref(field: PBIFieldRef) -> dict:
        inner = {"Expression": {"SourceRef": {"Source": source(field.entity)}}, "Property": field.property}
        if field.kind is FieldKind.MEASURE:
            return {"Measure": inner}
        if field.kind is FieldKind.AGGREGATION:
            return {"Aggregation": {"Expression": {"Column": inner}, "Function": field.function}}
        return {"Column": inner}

    column = ref(flt.field)
    if flt.kind in _BOUNDS:
        def compare(kind: int, value: str) -> dict:
            return {"Comparison": {"ComparisonKind": kind, "Left": column, "Right": {"Literal": {"Value": value}}}}

        conditions = [compare(kind, v) for kind, v in zip(_BOUNDS[flt.kind], flt.values, strict=True)]
        if len(conditions) == 1:  # "... and is not blank": a blank compares as 0, so "at least 0" kept it
            conditions.append({"Not": {"Expression": compare(0, "null")}})
        low, high = conditions
        return {
            "name": new_object_name(),
            "field": field_expression(flt.field),
            "type": "Advanced",
            "filter": {"Version": 2, "From": _from(aliases), "Where": [{"Condition": {"And": {"Left": low, "Right": high}}}]},
            "howCreated": "User",
        }
    if flt.kind in ("include", "exclude"):
        condition: dict = {"In": {"Expressions": [column], "Values": [[{"Literal": {"Value": v}}] for v in flt.values]}}
        if flt.kind == "exclude":
            condition = {"Not": {"Expression": condition}}
        return {
            "name": new_object_name(),
            "field": field_expression(flt.field),
            "type": "Categorical",
            "filter": {"Version": 2, "From": _from(aliases), "Where": [{"Condition": condition}]},
            "howCreated": "User",
        }
    assert flt.order_by is not None and flt.count
    order = ref(flt.order_by)
    subquery = {
        "Version": 2,
        "From": _from(aliases),
        "Select": [{**column, "Name": "field"}],
        "OrderBy": [{"Direction": 2 if flt.kind == "top" else 1, "Expression": order}],
        "Top": flt.count,
    }
    outer = {source(flt.field.entity): flt.field.entity}
    return {
        "name": new_object_name(),
        "field": field_expression(flt.field),
        "type": "TopN",
        "filter": {
            "Version": 2,
            "From": [{"Name": "subquery", "Expression": {"Subquery": {"Query": subquery}}, "Type": 2},
                     *({"Name": a, "Entity": e, "Type": 0} for a, e in outer.items())],
            "Where": [{"Condition": {"In": {"Expressions": [column], "Table": {"SourceRef": {"Source": "subquery"}}}}}],
        },
        "howCreated": "User",
    }


def _from(aliases: dict[str, str]) -> list[dict]:
    return [{"Name": alias, "Entity": entity, "Type": 0} for entity, alias in aliases.items()]


def _visual_body(visual: PBIVisual, query: dict | None) -> dict:
    body: dict = {
        "visualType": visual.visual_type,
        **({"query": query} if query is not None else {}),
        "drillFilterOtherVisuals": True,
    }
    container: dict = {}
    if visual.paragraphs:
        # No padding, as the base theme has for textboxes: a heading fills its zone as in Tableau.
        container["padding"] = [{"properties": {side: literal("0D") for side in ("top", "bottom", "left", "right")}}]
    if visual.background:
        container["background"] = [{"properties": {
            "show": literal("true"),
            "color": {"solid": {"color": string_literal(visual.background)}},
        }}]
    if visual.title or not visual.show_title:
        # A chart with no title object gets Power BI's own ("Sales by Region"): hiding needs show false.
        container["title"] = title_object(visual.title, show=visual.show_title)
    if visual.visual_type != "textbox":
        # Tableau has no subtitle. The base theme shows one on every visual, and with no text of
        # its own Power BI writes "<measure> by <category>" under the title (call_center).
        container["subTitle"] = [{"properties": {"show": literal("false")}}]
    if visual.tooltip_page:
        # Hovering this visual shows that report page as its tooltip.
        container["visualTooltip"] = [{"properties": {
            "show": literal("true"),
            "type": string_literal("Canvas"),
            "section": string_literal(visual.tooltip_page),
        }}]
    if container:
        body["visualContainerObjects"] = container
    objects: dict = {}
    if visual.data_bars and (bars := data_bars_object(visual)):
        objects["columnFormatting"] = bars
    if not visual.show_legend and (_LEGEND_ROLES & set(visual.wells) or _measures_on_axes(visual) > 1):
        objects["legend"] = [{"properties": {"show": literal("false")}}]
    if visual.paragraphs:
        objects["general"] = [{"properties": {"paragraphs": textbox_paragraphs(visual)}}]
    if visual.visual_type in _SMOOTHED_TYPES:
        # Tableau joins a line's points with straight segments; the base theme smooths them.
        objects["lineStyles"] = [{"properties": {"lineChartType": string_literal("linear")}}]
    if visual.visual_type == "cardVisual" and (visual.card_label or visual.card_reference):
        objects |= kpi_card_objects(visual)
    if visual.data_colors or visual.color_measure:
        objects["dataPoint"] = data_point_colours(visual)
    if objects:
        body["objects"] = objects
    return body


# The roles a chart draws a legend for.
_LEGEND_ROLES = {"Series", "Legend"}

# The visuals whose lines the base theme draws smoothed (lineStyles.lineChartType "smooth"; its
# "Straight line" style is "linear").
_SMOOTHED_TYPES = {
    "lineChart", "areaChart", "stackedAreaChart", "hundredPercentStackedAreaChart",
    "lineClusteredColumnComboChart", "lineStackedColumnComboChart",
}


def _measures_on_axes(visual: PBIVisual) -> int:
    """How many fields a chart plots on its value axes: with two or more, Power BI names them in a
    legend (spend_analytics: Value and Reference bars side by side)."""

    return len(visual.wells.get("Y", [])) + len(visual.wells.get("Y2", []))


def textbox_paragraphs(visual: PBIVisual) -> list[dict]:
    """A textbox's ``general.paragraphs``, as Desktop writes them: plain JSON (not literals), each
    paragraph a list of text runs with their style. A blank line is a run with no text."""

    paragraphs = []
    for paragraph in visual.paragraphs:
        runs = []
        for run in paragraph.runs:
            style: dict = {}
            if run.font:
                style["fontFamily"] = run.font
            if run.size:
                style["fontSize"] = f"{run.size:g}pt"
            if run.bold:
                style["fontWeight"] = "bold"
            if run.italic:
                style["fontStyle"] = "italic"
            if run.underline:
                style["textDecoration"] = "underline"
            if run.color:
                style["color"] = run.color
            runs.append({"value": run.value, **({"textStyle": style} if style else {})})
        entry: dict = {"textRuns": runs or [{"value": ""}]}
        if paragraph.align and paragraph.align != "left":
            entry["horizontalTextAlignment"] = paragraph.align
        paragraphs.append(entry)
    return paragraphs


# Data bar colours: the default theme's first data colour (what the report's charts use) and its
# red for negatives; no axis line.
_BAR_COLOURS = {"positiveColor": "#118DFF", "negativeColor": "#D64550", "axisColor": "#FFFFFF"}


def data_bars_object(visual: PBIVisual) -> list[dict]:
    """The ``columnFormatting`` entries drawing each measure of a table or matrix as a bar in its
    cells, the value beside it: Tableau's bar table (measures side by side, a bar per row).

    tableEx and pivotTable take ``dataBars`` per field, selected by the projection's queryRef
    (powerbi-core-visual-schema capabilities; Desktop-verified on sales_pipeline Stages and Size)."""

    entries = []
    for field in visual.wells.get("Values", []):
        if field.kind is FieldKind.COLUMN:
            continue
        bars = {key: {"solid": {"color": literal(f"'{colour}'")}} for key, colour in _BAR_COLOURS.items()}
        bars |= {"reverseDirection": literal("false"), "hideText": literal("false")}
        entries.append({"properties": {"dataBars": bars}, "selector": {"metadata": _refs(field)[0]}})
    return entries


def data_point_colours(visual: PBIVisual) -> list[dict]:
    """The ``dataPoint`` fills drawing the chart in Tableau's palette colours.

    - a value's colour: selected by a scope identity, the coloured column equal to the value;
    - a measure series' colour: selected by the series' queryRef;
    - the colour measure: "conditional formatting by field value", a fill read from the measure for
      every data point (a data wildcard selector, instances only)."""

    entries = []
    for colour in visual.data_colors:
        fill = {"fill": {"solid": {"color": string_literal(colour.color)}}}
        if colour.value is None:
            selector: dict = {"metadata": _refs(colour.field)[0]}
        else:
            selector = {"data": [{"scopeId": {"Comparison": {
                "ComparisonKind": 0,
                "Left": field_expression(colour.field),
                "Right": {"Literal": {"Value": colour.value}},
            }}}]}
        entries.append({"properties": fill, "selector": selector})
    if visual.color_measure is not None:
        entries.append({
            "properties": {"fill": {"solid": {"color": {"expr": field_expression(visual.color_measure)}}}},
            "selector": {"data": [{"dataViewWildcard": {"matchingOption": 1}}]},
        })
    return entries


def kpi_card_objects(visual: PBIVisual) -> dict:
    """A card laid out as Tableau's KPI text block: one tile, its label the block's heading, and the
    reference measure drawn under the callout with no title of its own.

    Each object is selected by the callout's queryRef. The reference label also needs a data
    wildcard selector and an id: with the metadata alone, or no selector, Desktop draws no
    reference label (Desktop-verified on superstore_business, Consumer Sales)."""

    callout = visual.wells.get("Data", [])
    if not callout:
        return {}
    selector = {"metadata": _refs(callout[0])[0]}
    objects: dict = {"layout": [{"properties": {"maxTiles": literal("1D")}}]}
    if visual.card_label:
        objects["label"] = [{"properties": {"show": literal("true"), "text": string_literal(visual.card_label)},
                             "selector": selector}]
    if visual.card_reference:
        objects["referenceLabel"] = [{
            # A property value is an expression: {"expr": {"Measure": ...}}. The bare measure is
            # ignored without an error (Desktop-verified).
            "properties": {"value": {"expr": field_expression(visual.card_reference)}},
            "selector": {"data": [{"dataViewWildcard": {"matchingOption": 0}}], **selector, "id": "1"},
        }]
        objects["referenceLabelTitle"] = [{"properties": {"show": literal("false")}, "selector": selector}]
    return objects


def title_object(title: str | None, show: bool = True) -> list[dict]:
    """The ``title`` visual container object showing ``title``, or with ``show=False`` keeping its
    text but drawing none."""

    properties = {"show": literal("true" if show else "false")}
    if title:
        properties["text"] = string_literal(title)
    return [{"properties": properties}]


def string_literal(text: str) -> dict:
    """A PBIR string literal, ``'text'`` (an embedded quote is doubled)."""

    return literal(f"'{text.replace(chr(39), chr(39) * 2)}'")


def literal(value: str) -> dict:
    return {"expr": {"Literal": {"Value": value}}}


def build_page_json(page: PBIReportPage) -> dict:
    raw: dict = {
        "$schema": f"{SCHEMA_BASE}/item/report/definition/page/2.1.0/schema.json",
        "name": page.name,
        "displayName": page.display_name,
        "displayOption": "ActualSize" if page.tooltip else "FitToPage",
        "height": page.height,
        "width": page.width,
    }
    if page.tooltip:
        raw.update({
            "type": "Tooltip",
            "visibility": "HiddenInViewMode",
            "pageBinding": {"name": new_object_name(), "type": "Tooltip"},
        })
    return raw


def projection(field: PBIFieldRef, active: bool) -> dict:
    query_ref, native_ref = _refs(field)
    projection = {
        "field": field_expression(field),
        "queryRef": query_ref,
        "nativeQueryRef": native_ref,
    }
    if active:
        projection["active"] = True
    return projection


def field_expression(field: PBIFieldRef) -> dict:
    source = {"Expression": {"SourceRef": {"Entity": field.entity}}, "Property": field.property}
    if field.kind is FieldKind.MEASURE:
        return {"Measure": source}
    if field.kind is FieldKind.AGGREGATION:
        return {"Aggregation": {"Expression": {"Column": source}, "Function": field.function}}
    return {"Column": source}


def _refs(field: PBIFieldRef) -> tuple[str, str]:
    if field.kind is FieldKind.AGGREGATION:
        short, label = _FUNC_NAMES.get(field.function or 0, ("Sum", "Sum"))
        return f"{short}({field.entity}.{field.property})", f"{label} of {field.property}"
    return f"{field.entity}.{field.property}", field.property
