"""Quick table calculations on a shelf (percent of total, running total, differences) as measures."""

from __future__ import annotations

import pytest

from t2pbi.ingest import load_workbook
from t2pbi.ir.powerbi_ir import FieldKind
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.quick_calcs import quick_calc
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import field_resolver, map_visuals
from t2pbi.parse import parse_workbook


def _sheet(tmp_path, instance: str, addressing: str, rows: str = "[d].[none:Channel:nk]", cols: str | None = None):
    cols = cols or f"[d].[{instance}]"
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Calls' name='d'>"
        "<column datatype='string' name='[Channel]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[Region]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Minutes]' role='measure' type='quantitative' />"
        "</datasource></datasources><worksheets><worksheet name='S'><table><view>"
        "<datasources><datasource name='d' /></datasources><datasource-dependencies datasource='d'>"
        f"<column-instance column='[Minutes]' derivation='Sum' name='[{instance}]' pivot='key' type='quantitative'>"
        f"{addressing}</column-instance></datasource-dependencies></view>"
        "<panes><pane><mark class='Bar' /></pane></panes>"
        f"<rows>{rows}</rows><cols>{cols}</cols></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    ws = workbook.worksheets[0]
    ref = next(r for r in [*ws.cols, *ws.rows] if r.table_calc)
    return ws, ref, field_resolver(workbook, model)


def test_percent_of_total_down_the_rows(tmp_path):
    # call_center "calls by channel": Channel on Rows, Table (down) = ordering-type "Columns".
    ws, ref, resolve = _sheet(tmp_path, "pcto:sum:Minutes:qk", "<table-calc ordering-type='Columns' type='PctTotal' />")

    calc = quick_calc(ws, ref, resolve)
    assert calc.name == "Sum of Minutes (% of Total along Channel)"
    assert calc.dax == "DIVIDE(SUM('Calls'[Minutes]), CALCULATE(SUM('Calls'[Minutes]), ALLSELECTED('Calls'[Channel])))"
    assert calc.format_string == "0.0%" and calc.table == "Calls"


def test_percent_of_total_with_nothing_addressed_is_of_the_grand_total(tmp_path):
    ws, ref, resolve = _sheet(tmp_path, "pcto:sum:Minutes:qk", "<table-calc ordering-type='Rows' type='PctTotal' />")

    assert quick_calc(ws, ref, resolve).dax.endswith("ALLSELECTED()))")


@pytest.mark.parametrize(
    ("instance", "body"),
    [
        ("cum:sum:Minutes:qk", ("SUMX(WINDOW(1, ABS, 0, REL, ALLSELECTED('Calls'[Channel]), "
                                "ORDERBY('Calls'[Channel], ASC)), CALCULATE(SUM('Calls'[Minutes])))")),
        ("pcdf:sum:Minutes:qk", "RETURN DIVIDE(cur - prev, ABS(prev))"),
        ("diff:sum:Minutes:qk", "RETURN IF(NOT ISBLANK(prev), cur - prev)"),
    ],
)
def test_running_and_difference_calcs_run_along_the_addressed_columns(tmp_path, instance, body):
    ws, ref, resolve = _sheet(tmp_path, instance, "<table-calc ordering-type='Columns' />")

    dax = quick_calc(ws, ref, resolve).dax
    assert dax.startswith("IF(ISINSCOPE('Calls'[Channel]), ") and body in dax


def test_each_ordered_column_gets_its_own_order(tmp_path):
    # sales_growth: ORDERBY(Year, Quarter) reads Quarter as Year's order; the engine fails the query.
    ws, ref, resolve = _sheet(tmp_path, "cum:sum:Minutes:qk", "<table-calc ordering-type='Columns' />",
                              rows="([d].[none:Region:nk] / [d].[none:Channel:nk])")

    assert "ORDERBY('Calls'[Region], ASC, 'Calls'[Channel], ASC)" in quick_calc(ws, ref, resolve).dax


def test_a_pane_calc_restarts_at_each_outer_header(tmp_path):
    # sales_growth: a running total per year, Year > Quarter across, ordering-type "Pane".
    ws, ref, resolve = _sheet(tmp_path, "cum:sum:Minutes:qk", "<table-calc ordering-type='Pane' />",
                              rows="[d].[cum:sum:Minutes:qk]", cols="([d].[none:Region:nk] / [d].[none:Channel:nk])")

    dax = quick_calc(ws, ref, resolve).dax
    assert "ALLSELECTED('Calls'[Channel])" in dax and "Region" not in dax


def _weekday_sheet(tmp_path, instance: str):
    """A sheet along a weekday: the model sorts the name column by its number column."""

    twb = tmp_path / "w.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Calls' name='d'>"
        "<column datatype='datetime' name='[When]' role='dimension' type='ordinal' />"
        "<column datatype='real' name='[Minutes]' role='measure' type='quantitative' />"
        "</datasource></datasources><worksheets><worksheet name='S'><table><view>"
        "<datasources><datasource name='d' /></datasources><datasource-dependencies datasource='d'>"
        "<column-instance column='[When]' derivation='Weekday' name='[wd:When:ok]' pivot='key' type='ordinal' />"
        f"<column-instance column='[Minutes]' derivation='Sum' name='[{instance}]' pivot='key' type='quantitative'>"
        "<table-calc ordering-type='Columns' /></column-instance></datasource-dependencies></view>"
        "<panes><pane><mark class='Bar' /></pane></panes>"
        f"<rows>[d].[wd:When:ok]</rows><cols>[d].[{instance}]</cols></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    return workbook, model


def test_a_window_along_a_sorted_name_holds_its_sort_column_and_follows_it(tmp_path):
    # call_center weekdays: a visual groups by Weekday and the Weekday Number it is sorted by. A
    # relation of the name alone keeps each mark's number filter: the previous day computes blank.
    _, model = _weekday_sheet(tmp_path, "diff:sum:Minutes:qk")

    dax = next(m.expression for m in model.tables[0].measures if "Difference" in m.name)
    assert "OFFSET(-1, ALLSELECTED('Calls'[When Weekday], 'Calls'[When Weekday Number]), " \
           "ORDERBY('Calls'[When Weekday Number], ASC))" in dax
    assert dax.startswith("IF(ISINSCOPE('Calls'[When Weekday]), ")


def test_a_percent_of_total_along_a_sorted_name_clears_its_sort_column_too(tmp_path):
    _, model = _weekday_sheet(tmp_path, "pcto:sum:Minutes:qk")

    dax = next(m.expression for m in model.tables[0].measures if "% of Total" in m.name)
    assert dax.endswith("ALLSELECTED('Calls'[When Weekday], 'Calls'[When Weekday Number])))")


def test_a_running_total_with_nothing_to_order_by_is_left_out(tmp_path):
    ws, ref, resolve = _sheet(tmp_path, "cum:sum:Minutes:qk", "<table-calc ordering-type='Rows' />")

    assert quick_calc(ws, ref, resolve) is None


def test_the_model_gets_the_measure_and_the_visual_binds_it(tmp_path):
    _sheet(tmp_path, "pcto:sum:Minutes:qk", "<table-calc ordering-type='Columns' type='PctTotal' />")
    workbook = parse_workbook(load_workbook(tmp_path / "x.twb"))
    model = map_model(workbook, MigrationReport()).model

    measure = next(m for m in model.tables[0].measures if m.name == "Sum of Minutes (% of Total along Channel)")
    assert measure.format_string == "0.0%"
    visual = map_visuals(workbook, model, MigrationReport())[0].visuals[0]
    bound = [(f.property, f.kind) for fields in visual.wells.values() for f in fields]
    assert (measure.name, FieldKind.MEASURE) in bound and ("Minutes", FieldKind.AGGREGATION) not in bound


def test_a_sort_by_the_base_follows_its_percent_of_total(tmp_path):
    # web_traffic sessions by device: sorted by SUM(sessions), showing its % of Total.
    twb = tmp_path / "x.twb"
    _sheet(tmp_path, "pcto:sum:Minutes:qk", "<table-calc ordering-type='Columns' type='PctTotal' />")
    sort = ("<shelf-sort-v2 dimension-to-sort='[d].[none:Channel:nk]' direction='DESC' "
            "measure-to-sort-by='[d].[sum:Minutes:qk]' shelf='rows' />")
    twb.write_text(twb.read_text(encoding="utf-8").replace("</view>", sort + "</view>"), encoding="utf-8")
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model

    visual = map_visuals(workbook, model, MigrationReport())[0].visuals[0]
    assert visual.sort_field is not None and visual.sort_field.property == "Sum of Minutes (% of Total along Channel)"
    assert visual.sort_descending
