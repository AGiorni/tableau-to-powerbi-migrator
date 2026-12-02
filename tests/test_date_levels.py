"""Date levels on shelves become calculated level columns of the date's table."""

from __future__ import annotations

from t2pbi.emit.pbir_writer import build_visual_json
from t2pbi.emit.tmdl_writer import render_semantic_model
from t2pbi.fidelity.expectations import FieldSpec
from t2pbi.fidelity.structural import matches
from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import map_visuals
from t2pbi.parse import parse_workbook

# medical_device_sales "Seasonality": units by MONTH(Order Date) buckets; australian_skills
# "Top 20": a MONTH(Date) = 7 filter; a continuous month axis (green pill).
_FILTER = (
    "<filter class='categorical' column='[ds].[mn:Order Date:ok]'>"
    "<groupfilter function='member' level='[mn:Order Date:ok]' member='7' /></filter>"
)


def _workbook(tmp_path, rows: str, filters: str = ""):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?>"
        "<workbook xmlns:user='http://www.tableausoftware.com/xml/user'><datasources>"
        "<datasource caption='Orders' name='ds'>"
        "<column datatype='datetime' name='[Order Date]' role='dimension' type='ordinal' />"
        "<column datatype='real' name='[Units]' role='measure' type='quantitative' />"
        "</datasource></datasources><worksheets>"
        "<worksheet name='S'><table><view><datasources><datasource name='ds' /></datasources>"
        f"{filters}</view><panes><pane><mark class='Bar' /></pane></panes>"
        f"<rows>[ds].[sum:Units:qk]</rows><cols>{rows}</cols></table></worksheet>"
        "</worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    return model, map_visuals(workbook, model, MigrationReport())[0].visuals[0]


def test_month_buckets_become_a_month_name_column_sorted_by_number(tmp_path):
    model, visual = _workbook(tmp_path, "[ds].[mn:Order Date:ok]", _FILTER)
    columns = {c.name: c for c in model.tables[0].columns}

    month = columns["Order Date Month"]
    assert month.expression == "IF(ISBLANK('Orders'[Order Date]), BLANK(), FORMAT('Orders'[Order Date], \"MMMM\"))"
    assert month.sort_by_column == "Order Date Month Number"
    assert columns["Order Date Month Number"].is_hidden
    assert [f.property for f in visual.wells["Category"]] == ["Order Date Month"]
    # MONTH(Order Date) = 7 filters the month number.
    flt = build_visual_json(visual)["filterConfig"]["filters"][0]["filter"]
    assert flt["Where"][0]["Condition"]["In"]["Values"] == [[{"Literal": {"Value": "7L"}}]]
    assert flt["Where"][0]["Condition"]["In"]["Expressions"][0]["Column"]["Property"] == "Order Date Month Number"

    tmdl = render_semantic_model(model)["tables/Orders.tmdl"]
    assert "sortByColumn: 'Order Date Month Number'" in tmdl


def test_a_continuous_month_is_a_month_start_date(tmp_path):
    model, visual = _workbook(tmp_path, "[ds].[tmn:Order Date:qk]")
    start = next(c for c in model.tables[0].columns if c.name == "Order Date Month Start")
    assert start.expression == (
        "IF(ISBLANK('Orders'[Order Date]), BLANK(), DATE(YEAR('Orders'[Order Date]), MONTH('Orders'[Order Date]), 1))"
    )
    assert start.format_string == "mmm yyyy"
    bound = build_visual_json(visual)["visual"]["query"]["queryState"]["Category"]["projections"][0]["field"]
    # The scorer reads the level column as the month level of Order Date.
    assert matches(FieldSpec("Order Date", "month"), bound, None)
    assert not matches(FieldSpec("Order Date", "year"), bound, None)
