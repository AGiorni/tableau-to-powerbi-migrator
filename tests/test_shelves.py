"""Shelf operators (cross ``*``, nest ``/``, side by side ``+``), dual axes, and what they map to."""

from __future__ import annotations

import pytest

from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import map_visuals
from t2pbi.parse import parse_workbook
from t2pbi.parse.tableau_parser import _parse_shelf

_FOLD = (
    "<style><style-rule element='axis'><encoding attr='space' class='1' field='[d].[{field}]' "
    "field-type='quantitative' fold='true' scope='cols' synchronized='true' type='space' />"
    "</style-rule></style>"
)


def _sheet(tmp_path, rows: str, cols: str, mark: str = "Automatic", style: str = "", encodings: str = "",
           panes: str = ""):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Deals' name='d'>"
        "<column datatype='string' name='[Rep]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[Stage]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Amount]' role='measure' type='quantitative' />"
        "<column datatype='real' name='[Profit]' role='measure' type='quantitative' />"
        "<column datatype='date' name='[Day]' role='dimension' type='ordinal' />"
        "<column caption='Deal Count' datatype='integer' name='[Calculation_1]' role='measure' "
        "type='quantitative'><calculation class='tableau' formula='COUNTD([Rep])' /></column>"
        "<column caption='1' datatype='integer' name='[Calculation_2]' role='measure' "
        "type='quantitative'><calculation class='tableau' formula='1' /></column>"
        "<column caption='Full Bar' datatype='integer' name='[Calculation_3]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula='{ FIXED : MAX({ FIXED [Stage] : SUM([Amount]) }) }' /></column>"
        "<column caption='Top' datatype='real' name='[Calculation_4]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula='WINDOW_MAX(SUM([Amount]))' /></column>"
        "<column caption='Per Stage' datatype='real' name='[Calculation_5]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula='{ FIXED [Stage] : SUM([Amount]) }' /></column>"
        "</datasource></datasources><worksheets><worksheet name='S'><table>"
        f"<view><datasources><datasource name='d' /></datasources></view>{style}"
        f"<panes><pane><mark class='{mark}' /><encodings>{encodings}</encodings></pane>{panes}</panes>"
        f"<rows>{rows}</rows><cols>{cols}</cols></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    return workbook.worksheets[0], map_visuals(workbook, model, MigrationReport())[0].visuals[0]


def _bound(visual) -> dict[str, list[str]]:
    return {role: [f.property for f in fields] for role, fields in visual.wells.items()}


@pytest.mark.parametrize(
    ("shelf", "fields"),
    [
        ("([d].[none:Rep:nk] * [d].[sum:Amount:qk])", ["Rep", "Amount"]),
        ("([d].[none:Rep:nk] / [d].[none:Stage:nk])", ["Rep", "Stage"]),  # nested
        ("([d].[sum:Amount:qk] + ([d].[sum:Profit:qk] + [d].[usr:Calculation_1:qk]))",  # side by side
         ["Amount", "Profit", "Calculation_1"]),
        ("[d].[:Measure Names]", []),
    ],
)
def test_every_field_on_a_shelf_is_read_whatever_the_operator(shelf, fields):
    assert [r.field for r in _parse_shelf(shelf)] == fields


def test_measures_side_by_side_become_a_table(tmp_path):
    # sales_pipeline "Pipeline by Stages": a column of bars per measure, each on its own axis.
    _, visual = _sheet(tmp_path, "[d].[none:Stage:nk]",
                       "([d].[sum:Amount:qk] + ([d].[usr:Calculation_1:qk] + [d].[min:Calculation_2:qk]))")

    assert visual.visual_type == "tableEx"
    # MIN(1) only positions a shape or label: it is no column of data.
    assert _bound(visual) == {"Values": ["Stage", "Amount", "Deal Count"]}
    assert visual.data_bars  # Automatic over discrete rows draws bars


@pytest.mark.parametrize(("cols", "style", "visual_type"), [
    # Tableau's donut: the pie twice on a dual axis of MIN(1), the second a blank circle on top.
    ("([d].[min:Calculation_2:qk] + [d].[min:Calculation_2:qk])", _FOLD.format(field="min:Calculation_2:qk"),
     "donutChart"),
    ("", "", "pieChart"),  # a plain pie
])
def test_a_pie_on_a_dual_axis_of_constants_is_a_donut(tmp_path, cols, style, visual_type):
    _, visual = _sheet(tmp_path, "", cols, "Pie", style,
                       encodings="<color column='[d].[none:Stage:nk]' /><wedge-size column='[d].[sum:Amount:qk]' />")

    assert visual.visual_type == visual_type
    assert _bound(visual) == {"Category": ["Stage"], "Y": ["Amount"]}


@pytest.mark.parametrize(("profit_mark", "amount_mark", "visual_type"), [
    ("Bar", "Automatic", "lineClusteredColumnComboChart"),  # Automatic along a continuous date: a line
    ("Line", "Bar", "lineClusteredColumnComboChart"),
    ("Bar", "Bar", None),  # two bar panes: no combo
])
def test_bars_and_a_line_on_a_dual_axis_are_a_combo_chart(tmp_path, profit_mark, amount_mark, visual_type):
    # superstore_analysis "Analysis Sales Trend": Profit bars and a Sales line by month, each on its
    # own axis; drawn as two lines on one axis.
    pane = "<pane id='{i}' y-axis-name='[d].[sum:{field}:qk]'><mark class='{mark}' /></pane>"
    _, visual = _sheet(
        tmp_path, "([d].[sum:Profit:qk] + [d].[sum:Amount:qk])", "[d].[tmn:Day:qk]",
        style=_FOLD.format(field="sum:Amount:qk").replace("scope='cols'", "scope='rows'"),
        panes=pane.format(i=1, field="Profit", mark=profit_mark) + pane.format(i=2, field="Amount", mark=amount_mark),
    )

    if visual_type is None:
        assert visual.visual_type != "lineClusteredColumnComboChart"
    else:
        assert visual.visual_type == visual_type
        bars, line = ("Profit", "Amount") if profit_mark == "Bar" else ("Amount", "Profit")
        assert _bound(visual)["Y"] == [bars] and _bound(visual)["Y2"] == [line]


def test_a_kpi_text_block_is_one_card_with_a_reference_label(tmp_path):
    # superstore_business "Total Sales": nothing on the shelves, the label lays the numbers out:
    # a heading, the value with its arrow, then "Previous 7 days: <prior> (<change>)". Bound field
    # by field, the card drew a row of tiny tiles.
    label = ("<customized-label><formatted-text><run>Sales</run><run>Æ\n</run>"
             "<run>&lt;[d].[sum:Amount:qk]&gt;&lt;[d].[usr:Calculation_1:qk]&gt;</run>"
             "<run>\nPrevious: &lt;</run><run>[d].[sum:Profit:qk]</run><run>&gt; (&quot;x&quot;)</run>"
             "</formatted-text></customized-label>")
    encodings = ("<text column='[d].[sum:Amount:qk]' /><text column='[d].[usr:Calculation_1:qk]' />"
                 "<text column='[d].[sum:Profit:qk]' />")
    ws, visual = _sheet(tmp_path, "", "", "Text", encodings=encodings + "</encodings>" + label + "<encodings>")

    assert [[p if isinstance(p, str) else p.field for p in line] for line in ws.label] == [
        ["Sales"], ["Amount", "Calculation_1"], ["Previous: ", "Profit", ' ("x")']]
    assert visual.visual_type == "cardVisual"
    assert _bound(visual) == {"Data": ["S (callout)"], "Tooltips": ["Amount", "Deal Count", "Profit"]}
    assert visual.card_label == "Sales"
    assert visual.card_reference.property == "S (reference)"

    # One tile; the heading as its label; the reference under the callout, selected as Desktop
    # needs it (with the metadata selector alone Desktop draws no reference label).
    from t2pbi.emit.pbir_writer import build_visual_json

    objects = build_visual_json(visual)["visual"]["objects"]
    callout = {"metadata": "Deals.S (callout)"}
    assert objects["layout"][0]["properties"]["maxTiles"]["expr"]["Literal"]["Value"] == "1D"
    assert objects["label"][0]["selector"] == callout
    assert objects["label"][0]["properties"]["text"]["expr"]["Literal"]["Value"] == "'Sales'"
    reference = objects["referenceLabel"][0]
    assert reference["properties"]["value"]["expr"]["Measure"]["Property"] == "S (reference)"
    assert reference["selector"] == {"data": [{"dataViewWildcard": {"matchingOption": 0}}], **callout, "id": "1"}
    assert objects["referenceLabelTitle"][0]["properties"]["show"]["expr"]["Literal"]["Value"] == "false"


def test_kpi_label_measures_join_the_lines_text_and_fields(tmp_path):
    label = ("<customized-label><formatted-text><run>&lt;[d].[sum:Amount:qk]&gt; CW</run><run>Æ\n</run>"
             "<run>&lt;[d].[sum:Profit:qk]&gt; PW</run></formatted-text></customized-label>")
    twb = tmp_path / "k.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Deals' name='d'>"
        "<column datatype='real' default-format='c&quot;$&quot;#,##0' name='[Amount]' role='measure' "
        "type='quantitative' /><column datatype='real' name='[Profit]' role='measure' type='quantitative' />"
        "</datasource></datasources><worksheets><worksheet name='K'><table>"
        "<view><datasources><datasource name='d' /></datasources></view>"
        f"<panes><pane><mark class='Text' /><encodings><text column='[d].[sum:Amount:qk]' />"
        f"<text column='[d].[sum:Profit:qk]' /></encodings>{label}</pane></panes>"
        "<rows /><cols /></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    model = map_model(parse_workbook(load_workbook(twb)), MigrationReport()).model
    measures = {m.name: m.expression for t in model.tables for m in t.measures}
    # A number keeps its Tableau format; a field without one is written as it is.
    assert measures["K (callout)"] == "FORMAT(SUM('Deals'[Amount]), \"\"\"$\"\"#,##0\") & \" CW\""
    assert measures["K (reference)"] == "SUM('Deals'[Profit]) & \" PW\""


@pytest.mark.parametrize("mark", ["Circle", "Shape"])
def test_a_list_laid_out_on_constant_axes_is_a_table(tmp_path, mark):
    # call_center's call log: a row per Id, MIN(1) repeated across Columns to space the panes out,
    # each pane showing one field as text. The text is the data; the constant is no column.
    _, visual = _sheet(
        tmp_path, "[d].[none:Rep:nk]", "([d].[min:Calculation_2:qk] + [d].[min:Calculation_2:qk])", mark,
        encodings="<text column='[d].[none:Stage:nk]' /><text column='[d].[sum:Amount:qk]' />"
                  "<color column='[d].[none:Stage:nk]' />",
    )

    assert visual.visual_type == "tableEx"
    assert _bound(visual) == {"Values": ["Rep", "Stage", "Amount"]}


@pytest.mark.parametrize(("mark", "bars"), [("Bar", True), ("Circle", False)])
def test_a_bar_table_draws_its_measures_as_data_bars(tmp_path, mark, bars):
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "([d].[sum:Amount:qk] + [d].[sum:Profit:qk])", mark=mark)

    assert visual.visual_type == "tableEx" and visual.data_bars is bars


def test_measures_side_by_side_per_member_become_a_matrix(tmp_path):
    # sales_growth "Sheet 3": YEAR(Date) * (Sales + % growth), a dimension on Rows.
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]",
                       "([d].[none:Stage:nk] * ([d].[sum:Amount:qk] + [d].[sum:Profit:qk]))")

    assert visual.visual_type == "pivotTable"
    assert _bound(visual) == {"Rows": ["Rep"], "Columns": ["Stage"], "Values": ["Amount", "Profit"]}


@pytest.mark.parametrize("mark", ["Text", "Square"])
def test_a_crosstab_becomes_a_matrix(tmp_path, mark):
    # sales_pipeline's calendar, hr_attrition's satisfaction grids: a highlight table's colour or a
    # text table's text is the cell; headers on both sides.
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "[d].[none:Stage:nk]", mark=mark,
                       encodings="<color column='[d].[sum:Profit:qk]' /><text column='[d].[sum:Amount:qk]' />")

    assert visual.visual_type == "pivotTable"
    assert _bound(visual) == {"Rows": ["Rep"], "Columns": ["Stage"], "Values": ["Amount", "Profit"]}


def test_a_grid_of_headers_with_no_measure_stays_a_table(tmp_path):
    # Buttons and selectors: shapes in a row of Property headers, nothing to aggregate.
    _, visual = _sheet(tmp_path, "", "[d].[none:Stage:nk]", mark="Shape")

    assert visual.visual_type == "tableEx"


def test_a_dual_axis_is_one_chart(tmp_path):
    # Amount drawn twice (bars + labels) on a folded axis: one axis, so still a bar chart.
    ws, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "([d].[sum:Amount:qk] + [d].[sum:Amount:qk])",
                        mark="Bar", style=_FOLD.format(field="sum:Amount:qk"))

    assert ws.dual_axes == {"cols": ["sum:Amount:qk"]}
    assert visual.visual_type == "clusteredBarChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount"]}  # bound once


def test_two_dual_axes_are_two_panes(tmp_path):
    # sales_pipeline "Pipeline by Rep": Amount and Deal Count each drawn twice, folded in pairs.
    cols = ("([d].[sum:Amount:qk] + ([d].[sum:Amount:qk] + ([d].[usr:Calculation_1:qk] + "
            "[d].[usr:Calculation_1:qk])))")
    style = _FOLD.format(field="sum:Amount:qk") + _FOLD.format(field="usr:Calculation_1:qk")
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", cols, mark="Bar", style=style)

    assert visual.visual_type == "tableEx"
    assert _bound(visual) == {"Values": ["Rep", "Amount", "Deal Count"]}


@pytest.mark.parametrize(
    ("track", "kept"),
    [
        ("sum:Calculation_3:qk", ["Amount"]),  # call_center sentiment: {FIXED : MAX(...)} behind the counts
        ("usr:Calculation_4:qk", ["Amount"]),  # web_traffic referral sites: WINDOW_MAX(x) behind x
        ("sum:Calculation_5:qk", ["Per Stage", "Amount"]),  # an LOD by Stage varies: data, kept
    ],
)
def test_a_constant_track_behind_a_dual_axis_is_dropped(tmp_path, track, kept):
    cols = f"([d].[{track}] + [d].[sum:Amount:qk])"
    _, visual = _sheet(tmp_path, "[d].[none:Stage:nk]", cols, mark="Bar", style=_FOLD.format(field="sum:Amount:qk"))

    assert visual.visual_type in ("clusteredBarChart", "barChart")
    assert _bound(visual)["Y"] == kept and "Tooltips" not in _bound(visual)


def test_a_discrete_measure_labels_the_rows_and_is_not_charted(tmp_path):
    # spend_analytics' top vendors: Rank / Vendor on Rows (Rank a discrete measure), spend on Columns.
    _, visual = _sheet(tmp_path, "([d].[usr:Calculation_1:ok] / [d].[none:Rep:nk])", "[d].[sum:Amount:qk]", mark="Bar")

    assert visual.visual_type == "clusteredBarChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount"], "Tooltips": ["Deal Count"]}


def test_measures_side_by_side_on_one_axis_are_not_stacked(tmp_path):
    # Split by a colour, one measure stacks; two measures take no legend and stay side by side.
    colour = "<color column='[d].[none:Stage:nk]' />"
    _, one = _sheet(tmp_path, "[d].[none:Rep:nk]", "[d].[sum:Amount:qk]", mark="Bar", encodings=colour)
    cols = "([d].[sum:Amount:qk] + [d].[sum:Profit:qk])"
    _, two = _sheet(tmp_path, "[d].[none:Rep:nk]", cols, mark="Bar", style=_FOLD.format(field="sum:Profit:qk"),
                    encodings=colour)

    assert one.visual_type == "barChart"
    assert two.visual_type == "clusteredBarChart" and _bound(two)["Y"] == ["Amount", "Profit"]


@pytest.mark.parametrize(("sized_by", "visual_type"), [("pcto:sum:Amount:qk", "hundredPercentStackedBarChart"),
                                                       ("sum:Amount:qk", "pivotTable")])
def test_squares_sized_by_their_share_of_the_row_are_a_100_percent_bar(tmp_path, sized_by, visual_type):
    # sales_pipeline Partner: each square as wide as its % of Total across Columns (Table across).
    # Sized by the amount itself (sales_pipeline's calendar), it stays a highlight table.
    size = (f"<style><style-rule element='mark'><encoding attr='size-bar' field='[d].[{sized_by}]' "
            "field-type='quantitative' type='centersize' /></style-rule></style>")
    cells = "<text column='[d].[pcto:sum:Amount:qk]' /><color column='[d].[pcto:sum:Amount:qk]' />"
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "[d].[none:Stage:nk]", mark="Square", style=size, encodings=cells)

    assert visual.visual_type == visual_type
    if visual_type == "hundredPercentStackedBarChart":
        assert _bound(visual) == {"Category": ["Rep"], "Series": ["Stage"],
                                  "Y": ["Sum of Amount (% of Total along Stage)"]}


@pytest.mark.parametrize(("day", "visual_type"), [("none:Day:qk", "lineChart"), ("none:Rep:nk", "clusteredColumnChart")])
def test_an_automatic_mark_along_an_exact_date_axis_is_a_line(tmp_path, day, visual_type):
    # medical PRODUCT INVENTORY BY WEEK (LINE): the exact date as a continuous axis, a line per
    # product in Tableau; drawn as columns because only date levels (tmn:, yr:) counted as an axis.
    _, visual = _sheet(tmp_path, "([d].[none:Stage:nk] * [d].[sum:Amount:qk])", f"[d].[{day}]")

    assert visual.visual_type == visual_type


def test_discrete_fields_only_make_a_text_table(tmp_path):
    # superstore_analysis: MONTH(Order Date) / SUM(Sales) as discrete headers, Profit in the cells.
    _, visual = _sheet(tmp_path, "([d].[none:Rep:nk] / [d].[sum:Amount:ok])", "",
                       encodings="<text column='[d].[sum:Profit:qk]' />")

    assert visual.visual_type == "tableEx"
    assert _bound(visual) == {"Values": ["Rep", "Amount", "Profit"]}


def test_a_map_locates_by_place_names_of_its_measures_table(tmp_path):
    # call_center: a shapefile's polygons (COLLECT(Geometry), NAME) under circles of the calls'
    # State. Power BI can't locate by a spatial object, and the shapefile isn't the calls' table.
    twb = tmp_path / "m.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource name='d'>"
        "<column datatype='string' name='[State]' role='dimension' semantic-role='[State].[Name]' type='nominal' />"
        "<column datatype='real' name='[Calls]' role='measure' type='quantitative' />"
        "<column datatype='spatial' name='[Geometry]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[NAME]' role='dimension' type='nominal' />"
        "<_.fcp.ObjectModelEncapsulateLegacy.true...object-graph><objects>"
        "<object caption='calls' id='calls'><properties><relation name='calls' table='[calls]' type='table' />"
        "</properties></object></objects></_.fcp.ObjectModelEncapsulateLegacy.true...object-graph>"
        "</datasource></datasources><worksheets><worksheet name='Map'><table>"
        "<view><datasources><datasource name='d' /></datasources></view>"
        "<panes><pane><mark class='Circle' /><encodings><lod column='[d].[clct:Geometry:nk]' />"
        "<lod column='[d].[none:State:nk]' /><size column='[d].[sum:Calls:qk]' /></encodings></pane></panes>"
        "<rows>[d].[Latitude (generated)]</rows><cols>[d].[Longitude (generated)]</cols>"
        "</table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    visual = map_visuals(workbook, model, MigrationReport())[0].visuals[0]

    assert visual.visual_type == "azureMap"
    assert _bound(visual) == {"Category": ["State"], "Size": ["Calls"]}


def _measure_values(*instances: str) -> str:
    """A Measure Names filter listing ``instances``: the measures Measure Values holds."""

    members = "".join(
        f"<groupfilter function='member' level='[:Measure Names]' member='&quot;[d].[{i}]&quot;' />"
        for i in instances
    )
    return f"<filter class='categorical' column='[d].[:Measure Names]'><groupfilter function='union'>{members}</groupfilter></filter>"


def test_measure_values_beside_a_measure_ride_as_tooltips(tmp_path):
    # call_center's KPI sparklines: a line of the measure, Measure Values (max/min dots) folded on it.
    ws, visual = _sheet(tmp_path, "([d].[sum:Amount:qk] + [d].[Multiple Values])", "[d].[none:Rep:nk]",
                        mark="Line", style=_measure_values("sum:Profit:qk"))

    assert ws.measure_values_on == ["rows"]
    assert visual.visual_type == "lineChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount"], "Tooltips": ["Profit"]}


def test_measure_values_alone_on_a_shelf_are_the_charted_measures(tmp_path):
    # superstore_analysis: Sales and Profit as two lines.
    _, visual = _sheet(tmp_path, "[d].[Multiple Values]", "[d].[none:Rep:nk]",
                       mark="Line", style=_measure_values("sum:Amount:qk", "sum:Profit:qk"))

    assert visual.visual_type == "lineChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount", "Profit"]}


def test_a_lollipop_becomes_bars(tmp_path):
    # call_center "calls by channel", medical "TOP 5 MARKETS": a line from MIN(1) to the value per
    # member (Measure Values on the path); the constant is no data.
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "([d].[Multiple Values] + [d].[min:Calculation_2:qk])",
                       mark="Line", style=_measure_values("min:Calculation_2:qk", "sum:Amount:qk"))

    assert visual.visual_type == "clusteredBarChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount"]}


def test_a_rank_header_orders_the_lollipop(tmp_path):
    # medical "TOP 5 MARKETS": a discrete rank before City orders the rows (#1 first); a measure
    # can't be a header in Power BI, so it rides as a tooltip and sorts the bars.
    _, visual = _sheet(tmp_path, "([d].[usr:Calculation_1:ok] / [d].[none:Rep:nk])",
                       "([d].[Multiple Values] + [d].[min:Calculation_2:qk])",
                       mark="Line", style=_measure_values("min:Calculation_2:qk", "sum:Amount:qk"))

    assert visual.visual_type == "clusteredBarChart"
    assert _bound(visual) == {"Category": ["Rep"], "Y": ["Amount"], "Tooltips": ["Deal Count"]}
    assert visual.sort_field.property == "Deal Count" and not visual.sort_descending


def test_measure_values_as_text_stay_a_table(tmp_path):
    _, visual = _sheet(tmp_path, "[d].[none:Rep:nk]", "[d].[Multiple Values]",
                       mark="Text", style=_measure_values("sum:Amount:qk", "sum:Profit:qk"))

    assert visual.visual_type == "tableEx"


def test_a_scatter_keeps_its_extra_measures_in_the_tooltips(tmp_path):
    _, visual = _sheet(tmp_path, "[d].[sum:Profit:qk]", "([d].[sum:Amount:qk] + [d].[usr:Calculation_1:qk])",
                       mark="Circle", encodings="<lod column='[d].[none:Rep:nk]' />")

    assert visual.visual_type == "scatterChart"
    assert _bound(visual)["X"] == ["Amount"] and _bound(visual)["Y"] == ["Profit"]
    assert _bound(visual)["Tooltips"] == ["Deal Count"]
