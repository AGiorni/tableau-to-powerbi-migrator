"""Worksheet filters: parsed from the Filters shelf, typed by the model column, written as
visual-level filters (Categorical In / Not In, TopN, Advanced for ranges). Seen across the Tableau Public corpus:
australian_skills' "Top 20 Demand vs Shortage" (Top 20 by SUM), member lists everywhere."""

from __future__ import annotations

import pytest

from t2pbi.emit.pbir_writer import build_visual_json
from t2pbi.ingest import load_workbook
from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIMeasure, PBIModel, PBITable
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import _filter_literal, map_visuals
from t2pbi.parse import parse_workbook


def _workbook(tmp_path, filters: str):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><worksheets>"
        "<worksheet name='S'><table><view><datasources><datasource name='ds' /></datasources>"
        f"{filters}</view>"
        "<panes><pane><mark class='Bar' /></pane></panes>"
        "<rows>[ds].[none:Region:nk]</rows><cols>[ds].[sum:Sales:qk]</cols></table></worksheet>"
        "</worksheets></workbook>",
        encoding="utf-8",
    )
    return parse_workbook(load_workbook(twb))


def _model():
    columns = [PBIColumn(name="Region", data_type=PBIDataType.STRING, source_column="Region"),
               PBIColumn(name="Year", data_type=PBIDataType.INT64, source_column="Year"),
               PBIColumn(name="Sales", data_type=PBIDataType.DOUBLE, source_column="Sales")]
    return PBIModel(name="M", tables=[PBITable(name="Orders", columns=columns)])


_INCLUDE = (
    "<filter class='categorical' column='[ds].[none:Region:nk]'>"
    "<groupfilter function='union' user:ui-enumeration='inclusive'>"
    "<groupfilter function='member' level='[none:Region:nk]' member='&quot;East&quot;' />"
    "<groupfilter function='member' level='[none:Region:nk]' member='&quot;O&apos;Hare&quot;' />"
    "</groupfilter></filter>"
)
_EXCLUDE = (
    "<filter class='categorical' column='[ds].[none:Year:nk]'>"
    "<groupfilter function='except' user:ui-enumeration='exclusive'>"
    "<groupfilter function='level-members' level='[none:Year:nk]' />"
    "<groupfilter function='member' level='[none:Year:nk]' member='2019' /></groupfilter></filter>"
)
_TOP = (
    "<filter class='categorical' column='[ds].[none:Region:nk]'>"
    "<groupfilter count='20' end='top' function='end' units='records' user:ui-marker='end'>"
    "<groupfilter direction='DESC' expression='SUM([Sales])' function='order'>"
    "<groupfilter function='level-members' level='[none:Region:nk]' /></groupfilter></groupfilter></filter>"
)
# Keeps every member: changes nothing. A dashboard action's filter: the viewer's selection.
_NO_OPS = (
    "<filter class='categorical' column='[ds].[none:Region:nk]'>"
    "<groupfilter function='level-members' level='[none:Region:nk]' /></filter>"
    "<filter class='categorical' column='[ds].[none:Region:nk]'>"
    "<groupfilter function='member' level='[none:Region:nk]' member='&quot;West&quot;' "
    "user:ui-action-filter='[Action1]' /></filter>"
)


def test_filters_are_parsed_from_the_filters_shelf(tmp_path):
    sheet = _workbook(tmp_path, _INCLUDE + _EXCLUDE + _TOP + _NO_OPS).worksheets[0]
    assert [(f.kind, f.field.field, f.members, f.count, f.by) for f in sheet.filters] == [
        ("include", "Region", ['"East"', "\"O'Hare\""], None, None),
        ("exclude", "Year", ["2019"], None, None),
        ("top", "Region", [], 20, "SUM([Sales])"),
    ]


def test_filters_become_visual_level_filters(tmp_path):
    workbook = _workbook(tmp_path, _INCLUDE + _EXCLUDE + _TOP)
    report = MigrationReport()
    visual = map_visuals(workbook, _model(), report)[0].visuals[0]

    filters = build_visual_json(visual)["filterConfig"]["filters"]

    include, exclude, top = filters
    assert include["type"] == "Categorical"
    assert include["filter"]["From"] == [{"Name": "f0t0", "Entity": "Orders", "Type": 0}]
    values = include["filter"]["Where"][0]["Condition"]["In"]["Values"]
    assert values == [[{"Literal": {"Value": "'East'"}}], [{"Literal": {"Value": "'O''Hare'"}}]]
    assert exclude["filter"]["Where"][0]["Condition"]["Not"]["Expression"]["In"]["Values"] == [
        [{"Literal": {"Value": "2019L"}}]]
    assert top["type"] == "TopN"
    query = top["filter"]["From"][0]["Expression"]["Subquery"]["Query"]
    assert query["Top"] == 20 and query["OrderBy"][0]["Direction"] == 2
    assert query["OrderBy"][0]["Expression"]["Aggregation"]["Function"] == 0  # SUM of Sales
    assert top["filter"]["Where"][0]["Condition"]["In"]["Table"] == {"SourceRef": {"Source": "subquery"}}
    assert not [i for i in report.issues if "Filters not migrated" in i.message]


def test_a_filter_on_every_sheet_of_a_datasource_filters_each_sheet(tmp_path):
    # account_management: one parent account, filtered in <shared-views> for every datasource
    # ("all using related data sources"): each targets its own datasource's field. Sheets showed
    # every account's totals.
    twb = tmp_path / "x.twb"
    sheet = ("<worksheet name='{name}'><table><view><datasources><datasource name='{ds}' /></datasources>{own}"
             "</view><panes><pane><mark class='Bar' /></pane></panes>"
             "<rows>[{ds}].[none:Region:nk]</rows><cols>[{ds}].[sum:Sales:qk]</cols></table></worksheet>")
    own = ("<filter class='categorical' column='[b].[none:Account:nk]'><groupfilter function='member' "
           "level='[none:Account:nk]' member='&quot;Acme&quot;' /></filter>")
    shared = ("<shared-view name='{ds}'><filter class='categorical' column='[a].[none:Account:nk]' context='true'>"
              "<groupfilter function='member' level='[none:Account:nk]' member='&quot;Top 4&quot;' />{target}"
              "</filter></shared-view>")
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><worksheets>"
        + sheet.format(name="A", ds="a", own="") + sheet.format(name="B", ds="b", own=own)
        + sheet.format(name="C", ds="c", own="")
        + "</worksheets><shared-views>"
        + shared.format(ds="a", target="")
        + shared.format(ds="b", target="<target field='[b].[none:Account:nk]' />")
        + "</shared-views></workbook>",
        encoding="utf-8",
    )
    a, b, c = parse_workbook(load_workbook(twb)).worksheets

    assert [(f.field.datasource, f.field.field, f.members) for f in a.filters] == [("a", "Account", ['"Top 4"'])]
    assert [f.members for f in b.filters] == [['"Acme"']]  # the sheet's own filter on the field wins
    assert c.filters == []  # a datasource with no shared filter


def test_a_null_member_is_kept(tmp_path):
    # account_management, sales_summary: Tableau writes a null member as %null%.
    nulls = _INCLUDE.replace("&quot;East&quot;", "%null%")
    visual = map_visuals(_workbook(tmp_path, nulls), _model(), MigrationReport())[0].visuals[0]
    (flt,) = visual.filters
    assert flt.values == ["null", "'O''Hare'"]


def test_a_filter_that_cannot_be_expressed_is_reported(tmp_path):
    bad = _EXCLUDE.replace("2019", "&quot;twenty&quot;")  # a text member of a whole-number column
    report = MigrationReport()
    visual = map_visuals(_workbook(tmp_path, bad), _model(), report)[0].visuals[0]
    assert not visual.filters
    assert any("Filters not migrated" in i.message and "Year" in i.message for i in report.issues)


def _relative(period: str, first: int, last: int, anchor: str | None = "#2018-08-31 00:00:00#") -> str:
    anchored = f" period-anchor='{anchor}'" if anchor else ""
    return (f"<filter class='relative-date' column='[ds].[none:Closed:qk]' first-period='{first}' "
            f"include-future='true' include-null='false' last-period='{last}'{anchored} period-type='{period}' />")


def test_an_anchored_relative_date_filter_is_a_date_range(tmp_path):
    # sales_growth "Last 3 years" as of 2018-08-31; sales_summary the last 14 quarters.
    cases = [("year", -2, 0, "2016-01-01", "2019-01-01"), ("quarter", -13, 0, "2015-04-01", "2018-10-01"),
             ("month", 0, 0, "2018-08-01", "2018-09-01"), ("week", -1, 0, "2018-08-19", "2018-09-02"),
             ("day", -6, 0, "2018-08-25", "2018-09-01")]
    for period, first, last, low, high in cases:
        sheet = _workbook(tmp_path, _relative(period, first, last)).worksheets[0]
        assert [(f.kind, f.low, f.high) for f in sheet.filters] == [("range", low, high)], period
    # Without an anchor it moves with today's date: not read.
    assert _workbook(tmp_path, _relative("year", -2, 0, anchor=None)).worksheets[0].filters == []


def test_a_date_range_becomes_an_advanced_filter(tmp_path):
    model = _model()
    model.tables[0].columns.append(PBIColumn(name="Closed", data_type=PBIDataType.DATE_TIME, source_column="Closed"))
    visual = map_visuals(_workbook(tmp_path, _relative("year", -2, 0)), model, MigrationReport())[0].visuals[0]

    (flt,) = build_visual_json(visual)["filterConfig"]["filters"]
    assert flt["type"] == "Advanced"
    both = flt["filter"]["Where"][0]["Condition"]["And"]
    assert [(c["Comparison"]["ComparisonKind"], c["Comparison"]["Right"]["Literal"]["Value"])
            for c in (both["Left"], both["Right"])] == [(2, "datetime'2016-01-01T00:00:00'"),
                                                        (3, "datetime'2019-01-01T00:00:00'")]


def _ranked(tmp_path, formula: str, members: range, sort: str = ""):
    """spend_analytics' Top 8 idiom: a filter keeping ranks 1..N of a table calculation that runs
    along Vendor."""

    twb = tmp_path / "r.twb"
    kept = "".join(f"<groupfilter function='member' level='[usr:Calculation_1:ok]' member='{n}' />" for n in members)
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook xmlns:user='http://www.tableausoftware.com/xml/user'>"
        "<datasources><datasource caption='Spend' name='d'>"
        "<column datatype='string' name='[Vendor]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Amount]' role='measure' type='quantitative' />"
        "<column caption='Rank' datatype='integer' name='[Calculation_1]' role='measure' type='ordinal'>"
        f"<calculation class='tableau' formula=\"{formula}\" /></column>"
        "</datasource></datasources><worksheets><worksheet name='S'><table><view>"
        "<datasources><datasource name='d' /></datasources><datasource-dependencies datasource='d'>"
        "<column-instance column='[Calculation_1]' derivation='User' name='[usr:Calculation_1:ok]' pivot='key' "
        "type='ordinal'><table-calc ordering-field='[d].[Vendor]' ordering-type='Field' /></column-instance>"
        "</datasource-dependencies>"
        "<filter class='categorical' column='[d].[usr:Calculation_1:ok]'>"
        f"<groupfilter function='union' user:ui-enumeration='inclusive'>{kept}</groupfilter></filter>"
        f"{sort}</view><panes><pane><mark class='Bar' /></pane></panes>"
        "<rows>[d].[none:Vendor:nk]</rows><cols>[d].[sum:Amount:qk]</cols></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    report = MigrationReport()
    return map_visuals(workbook, model, report)[0].visuals[0], report


_SORT_DESC = ("<shelf-sorts><shelf-sort-v2 dimension-to-sort='[d].[none:Vendor:nk]' direction='DESC' "
              "is-on-innermost-dimension='true' measure-to-sort-by='[d].[sum:Amount:qk]' shelf='rows' /></shelf-sorts>")
# The dimension's Sort dialog, "by field" (medical TOP 5 MARKETS: City by SUM(Sales), descending).
_FIELD_SORT_DESC = "<computed-sort column='[d].[none:Vendor:nk]' direction='DESC' using='[d].[sum:Amount:qk]' />"


def test_a_field_sort_orders_the_visual(tmp_path):
    visual, _ = _ranked(tmp_path, "INDEX()", range(1, 4), _FIELD_SORT_DESC)
    assert (visual.sort_field.property, visual.sort_descending) == ("Amount", True)


def test_a_sort_by_a_measure_the_chart_doesnt_show_rides_as_a_tooltip(tmp_path):
    # web_traffic: each KPI's bars sorted by the selected KPI's value, not on the chart.
    hidden = "<computed-sort column='[d].[none:Vendor:nk]' direction='DESC' using='[d].[usr:Calculation_1:ok]' />"
    visual, _ = _ranked(tmp_path, "SUM([Amount]) * 2", range(1, 1), hidden)
    assert visual.visual_type == "clusteredBarChart"
    assert [f.property for f in visual.wells["Tooltips"]] == ["Rank"]
    assert (visual.sort_field.property, visual.sort_descending) == ("Rank", True)


@pytest.mark.parametrize(
    ("formula", "sort", "kind"),
    [
        ("RANK_UNIQUE(ZN(SUM([Amount])),'desc')", "", "top"),  # spend_analytics: top 8 vendors by spend
        ("RANK(SUM([Amount]), 'asc')", "", "bottom"),
        ("INDEX()", _SORT_DESC, "top"),  # web_traffic: the first 15 sources, sorted by sessions
        ("INDEX()", _FIELD_SORT_DESC, "top"),  # sorted in the dimension's Sort dialog instead
    ],
)
def test_a_filter_on_ranks_one_to_n_is_a_top_n(tmp_path, formula, sort, kind):
    visual, report = _ranked(tmp_path, formula, range(1, 4), sort)

    (flt,) = visual.filters
    assert (flt.kind, flt.field.property, flt.count) == (kind, "Vendor", 3)
    assert (flt.order_by.property, flt.order_by.function) == ("Amount", 0)
    assert not [i for i in report.issues if "Filters not migrated" in i.message]


def test_ranks_that_are_not_one_to_n_are_not_a_top_n(tmp_path):
    # Ranks 2..3 aren't a Top N, nor is a position over marks in no measure's order.
    for formula, members, sort in [("RANK(SUM([Amount]))", range(2, 4), ""), ("INDEX()", range(1, 4), "")]:
        visual, report = _ranked(tmp_path, formula, members, sort)
        assert not visual.filters
        assert any("Filters not migrated" in i.message for i in report.issues)


def test_a_run_of_members_is_a_between_filter(tmp_path):
    # sales_pipeline Primary Competitor: "Big Box Corp." .. "iFan Distributors Inc." (the null left out).
    run = ("<filter class='categorical' column='[ds].[none:Region:nk]'>"
           "<groupfilter from='&quot;Central&quot;' function='range' level='[none:Region:nk]' to='&quot;West&quot;' "
           "user:ui-enumeration='inclusive' /></filter>")
    workbook = _workbook(tmp_path, run)
    assert [(f.kind, f.members) for f in workbook.worksheets[0].filters] == [("between", ['"Central"', '"West"'])]

    (flt,) = build_visual_json(map_visuals(workbook, _model(), MigrationReport())[0].visuals[0])["filterConfig"]["filters"]
    both = flt["filter"]["Where"][0]["Condition"]["And"]
    assert flt["type"] == "Advanced"
    assert [(c["Comparison"]["ComparisonKind"], c["Comparison"]["Right"]["Literal"]["Value"])
            for c in (both["Left"], both["Right"])] == [(2, "'Central'"), (4, "'West'")]


def test_filter_literals_follow_the_column_type():
    assert _filter_literal('"East"', PBIDataType.STRING) == "'East'"
    assert _filter_literal("3", PBIDataType.INT64) == "3L"
    assert _filter_literal("2.5", PBIDataType.DOUBLE) == "2.5D"
    assert _filter_literal("true", PBIDataType.BOOLEAN) == "true"
    assert _filter_literal("#2018-03-01 00:00:00#", PBIDataType.DATE_TIME) == "datetime'2018-03-01T00:00:00'"
    assert _filter_literal(None, PBIDataType.STRING) == "null"
    assert _filter_literal('"x"', PBIDataType.INT64) is None


# --- Ranges of values (quantitative filters) -------------------------------------------------


def _range(column: str, low: str | None = None, high: str | None = None, included: str = "in-range") -> str:
    ends = "".join(f"<{tag}>{value}</{tag}>" for tag, value in (("min", low), ("max", high)) if value)
    return f"<filter class='quantitative' column='[ds].[{column}]' included-values='{included}'>{ends}</filter>"


def _range_model(ratio: str = "DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))") -> PBIModel:
    model = _model()
    model.tables[0].columns.append(PBIColumn(name="Called", data_type=PBIDataType.DATE_TIME, source_column="Called"))
    model.tables[0].measures.append(PBIMeasure(name="Ratio", expression=ratio))
    return model


def _filters(tmp_path, xml: str, model: PBIModel | None = None):
    report = MigrationReport()
    visual = map_visuals(_workbook(tmp_path, xml), model or _range_model(), report)[0].visuals[0]
    return visual, [i.message for i in report.issues if "Filters not migrated" in i.message]


@pytest.mark.parametrize(("xml", "kind", "values"), [
    # Book1: the ends are the exact values of two marks, rounded outwards so both stay.
    (_range("usr:Ratio:qk", "-0.32850205586275333", "0.36983661545120106"), "between",
     ["-0.3285020559D", "0.3698366155D"]),
    (_range("usr:Ratio:qk", "71.099999999999994", "4039.7000000000003"), "between", ["71.1D", "4039.700001D"]),
    (_range("sum:Sales:qk", "2", "8"), "between", ["2.0D", "8.0D"]),
    (_range("usr:Ratio:qk", low="0"), "at_least", ["0.0D"]),
    (_range("none:Sales:qk", high="1000000"), "at_most", ["1000000.0D"]),
    (_range("none:Year:qk", "2018.5", "2020.5"), "between", ["2019L", "2020L"]),  # whole numbers only
    (_range("none:Called:qk", "#2020-10-01#", "#2020-10-30#"), "between",
     ["datetime'2020-10-01T00:00:00'", "datetime'2020-10-30T00:00:00'"]),
    (_range("none:Called:qk", included="null"), "include", ["null"]),
    (_range("none:Called:qk", included="non-null"), "exclude", ["null"]),
])
def test_a_range_of_values_is_a_filter(tmp_path, xml, kind, values):
    visual, unmigrated = _filters(tmp_path, xml)
    assert [(f.kind, f.values) for f in visual.filters] == [(kind, values)]
    assert not unmigrated


@pytest.mark.parametrize("xml", [_range("sum:Sales:qk", included="all"), _range("sum:Sales:qk")])
def test_a_range_that_keeps_everything_is_no_filter(tmp_path, xml):
    visual, unmigrated = _filters(tmp_path, xml)
    assert not visual.filters and not unmigrated


@pytest.mark.parametrize(("xml", "ratio", "why"), [
    (_range("none:Region:qk", "1", "2"), "1", "on a string column"),
    (_range("none:Sales:qk", "#2020-10-01#"), "1", "on a double column"),
    (_range("usr:Ratio:qk", "0", "1", "in-range-or-null"), "1", "keeps nulls too"),
    (_range("none:Ratio:qk", "0", "1"), "1", "its none values"),  # tested per row, but a measure here
    # A measure left BLANK() is 0 to the filter: it would empty the visual, or do nothing.
    (_range("usr:Ratio:qk", "2", "8"), "BLANK()", "isn't translated"),
])
def test_a_range_that_cannot_be_expressed_is_reported(tmp_path, xml, ratio, why):
    visual, unmigrated = _filters(tmp_path, xml, _range_model(ratio))
    assert not visual.filters
    assert len(unmigrated) == 1 and why in unmigrated[0]


def test_a_range_on_a_measure_is_written_on_the_measure(tmp_path):
    visual, _ = _filters(tmp_path, _range("usr:Ratio:qk", "-0.5", "0.5"))
    (flt,) = build_visual_json(visual)["filterConfig"]["filters"]

    assert flt["type"] == "Advanced" and "Measure" in flt["field"]
    both = flt["filter"]["Where"][0]["Condition"]["And"]
    assert [both[side]["Comparison"]["ComparisonKind"] for side in ("Left", "Right")] == [2, 4]
    assert both["Left"]["Comparison"]["Left"]["Measure"]["Property"] == "Ratio"


def test_an_open_range_leaves_blanks_out(tmp_path):
    # web_traffic keeps changes of 0 or more: a blank compares as 0 in Power BI, and Tableau drops it.
    visual, _ = _filters(tmp_path, _range("usr:Ratio:qk", low="0"))
    (flt,) = build_visual_json(visual)["filterConfig"]["filters"]

    both = flt["filter"]["Where"][0]["Condition"]["And"]
    assert both["Left"]["Comparison"]["ComparisonKind"] == 2
    blank = both["Right"]["Not"]["Expression"]["Comparison"]
    assert blank["ComparisonKind"] == 0 and blank["Right"] == {"Literal": {"Value": "null"}}


def test_a_range_on_every_sheet_of_a_datasource_filters_each_sheet(tmp_path):
    # Book1: the profit ratio slider applies to "all using this data source".
    twb = tmp_path / "x.twb"
    sheet = ("<worksheet name='{name}'><table><view><datasources><datasource name='ds' /></datasources></view>"
             "<panes><pane><mark class='Bar' /></pane></panes>"
             "<rows>[ds].[none:Region:nk]</rows><cols>[ds].[sum:Sales:qk]</cols></table></worksheet>")
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><worksheets>"
        + sheet.format(name="A") + sheet.format(name="B") + "</worksheets><shared-views><shared-view name='ds'>"
        + _range("usr:Ratio:qk", "-0.3", "0.4") + "</shared-view></shared-views></workbook>", encoding="utf-8")
    for ws in parse_workbook(load_workbook(twb)).worksheets:
        assert [(f.field.field, f.kind, f.low, f.high) for f in ws.filters] == [("Ratio", "interval", "-0.3", "0.4")]
