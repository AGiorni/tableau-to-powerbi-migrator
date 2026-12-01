"""A shelf field resolves in its own datasource when another datasource has a field of its name."""

from __future__ import annotations

from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.mapping.visual_mapper import map_visuals
from t2pbi.parse import parse_workbook


def _visual(tmp_path, rows: str):
    # call_center: "Call Center Category"[Category] is shown "Call Center", a column name the
    # calls table has too. sales_summary: both datasources have "Number of Records".
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        "<datasource caption='Category' name='cat'>"
        "<column caption='Call Center' datatype='string' name='[Category]' role='dimension' type='nominal' />"
        "<column caption='Number of Records' datatype='integer' name='[Number of Records]' role='measure' "
        "type='quantitative'><calculation class='tableau' formula='1' /></column>"
        "</datasource>"
        "<datasource caption='Calls' name='calls'>"
        "<column datatype='string' name='[Call Center]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Duration]' role='measure' type='quantitative' />"
        "<column caption='Number of Records' datatype='integer' name='[Number of Records]' role='measure' "
        "type='quantitative'><calculation class='tableau' formula='1' /></column>"
        "</datasource></datasources><worksheets>"
        "<worksheet name='S'><table><view><datasources><datasource name='cat' /></datasources></view>"
        f"<panes><pane><mark class='Bar' /></pane></panes><rows>{rows}</rows>"
        "<cols>[cat].[sum:Number of Records:qk]</cols></table></worksheet>"
        "</worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model
    return map_visuals(workbook, model, MigrationReport())[0].visuals[0]


def test_a_shelf_field_resolves_in_its_own_datasource(tmp_path):
    visual = _visual(tmp_path, "[cat].[none:Category:nk]")
    fields = [f for well in visual.wells.values() for f in well]

    assert {(f.entity, f.property) for f in fields} == {("Category", "Call Center"), ("Category", "Number of Records")}
