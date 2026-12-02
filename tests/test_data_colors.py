"""Tableau's palette colours on the charts: per value, and by a highlighting calculation."""

from __future__ import annotations

from t2pbi.emit.pbir_writer import build_visual_json
from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import map_visuals
from t2pbi.parse import parse_workbook

_PALETTES = (
    "<style><style-rule element='mark'>"
    "<encoding attr='color' field='[none:Sentiment:nk]' type='palette'>"
    "<map to='#78bd38'><bucket>&quot;Positive&quot;</bucket></map>"
    "<map to='#e6e6e6'><bucket>&quot;Negative&quot;</bucket></map></encoding>"
    "<encoding attr='color' field='[usr:Calculation_1:nk]' type='palette'>"
    "<map to='#78bd38'><bucket>true</bucket></map><map to='#e6e6e6'><bucket>false</bucket></map></encoding>"
    "<encoding attr='color' field='[:Measure Names]' type='palette'>"
    "<map to='#000000'><bucket>&quot;[d].[sum:Calls:qk]&quot;</bucket></map>"
    "<map to='#08a8d8'><bucket>&quot;[d].[sum:Handled:qk]&quot;</bucket></map></encoding>"
    "</style-rule></style>"
)


def _visual(tmp_path, color: str, rows: str = "[d].[sum:Calls:qk]", mark: str = "Bar"):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Calls' name='d'>"
        "<column datatype='string' name='[Reason]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[Sentiment]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Calls]' role='measure' type='quantitative' />"
        "<column datatype='real' name='[Handled]' role='measure' type='quantitative' />"
        "<column caption='Top Reason' datatype='boolean' name='[Calculation_1]' role='dimension' type='nominal'>"
        "<calculation class='tableau' formula='SUM([Calls]) = WINDOW_MAX(SUM([Calls]))' /></column>"
        f"{_PALETTES}</datasource></datasources><worksheets><worksheet name='S'><table>"
        "<view><datasources><datasource name='d' /></datasources></view>"
        f"<panes><pane><mark class='{mark}' /><encodings><color column='[d].[{color}]' /></encodings></pane></panes>"
        f"<rows>{rows}</rows><cols>[d].[none:Reason:nk]</cols></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    visual = map_visuals(workbook, model, MigrationReport())[0].visuals[0]
    return model, visual


def test_a_series_is_drawn_in_tableaus_palette_colours(tmp_path):
    # call_center "call log": bars split by Sentiment, each sentiment the colour its author set.
    _, visual = _visual(tmp_path, "none:Sentiment:nk")

    assert [f.property for f in visual.wells["Series"]] == ["Sentiment"]
    assert {(c.value, c.color) for c in visual.data_colors} == {("'Positive'", "#78bd38"), ("'Negative'", "#e6e6e6")}
    fills = build_visual_json(visual)["visual"]["objects"]["dataPoint"]
    comparison = fills[0]["selector"]["data"][0]["scopeId"]["Comparison"]
    assert comparison["Left"]["Column"]["Property"] == "Sentiment"
    assert {f["properties"]["fill"]["solid"]["color"]["expr"]["Literal"]["Value"] for f in fills} == {
        "'#78bd38'", "'#e6e6e6'"}


def test_a_highlighting_calculation_colours_the_bars_through_a_measure(tmp_path):
    # call_center "calls by reason": the top reason's bar green, the others grey, coloured by a
    # true/false calculation the chart doesn't draw.
    model, visual = _visual(tmp_path, "usr:Calculation_1:nk")

    colour = next(m for t in model.tables for m in t.measures if m.name == "Top Reason (colour)")
    assert colour.is_hidden
    assert colour.expression == 'VAR v = [Top Reason]\nRETURN IFERROR(IF(v, "#78bd38", "#e6e6e6"), BLANK())'
    assert visual.visual_type == "clusteredColumnChart"
    assert visual.color_measure.property == "Top Reason (colour)"
    fill = build_visual_json(visual)["visual"]["objects"]["dataPoint"][0]
    assert fill["properties"]["fill"]["solid"]["color"]["expr"]["Measure"]["Property"] == "Top Reason (colour)"
    assert fill["selector"] == {"data": [{"dataViewWildcard": {"matchingOption": 1}}]}


def test_measures_coloured_by_measure_names_keep_their_colours(tmp_path):
    # call_center's KPI lines: the value line black, its markers blue, coloured by Measure Names.
    _, visual = _visual(tmp_path, ":Measure Names", "([d].[sum:Calls:qk] + [d].[sum:Handled:qk])", "Line")

    assert {(c.field.property, c.color) for c in visual.data_colors} == {("Calls", "#000000"), ("Handled", "#08a8d8")}
    fills = build_visual_json(visual)["visual"]["objects"]["dataPoint"]
    assert {f["selector"]["metadata"] for f in fills} == {"Sum(Calls.Calls)", "Sum(Calls.Handled)"}


def test_a_chart_without_a_palette_keeps_power_bis_colours(tmp_path):
    _, visual = _visual(tmp_path, "none:Reason:nk")

    assert not visual.data_colors and visual.color_measure is None
    assert "dataPoint" not in build_visual_json(visual)["visual"].get("objects", {})
