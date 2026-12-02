"""Tableau sets become TRUE/FALSE calculated columns."""

from __future__ import annotations

from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook

_USER = "xmlns:user='http://www.tableausoftware.com/xml/user'"


def _group(caption: str, body: str) -> str:
    return f"<group {_USER} caption='{caption}' name='[{caption}]' user:ui-builder='filter-group'>{body}</group>"


def _workbook(tmp_path):
    sets = "".join([
        # hr_attrition: a member list.
        _group("Attrition Set", "<groupfilter function='member' level='[Attrition]' member='&quot;Yes&quot;' />"),
        _group("Not Low", "<groupfilter function='except'><groupfilter function='level-members' level='[Level]' />"
                          "<groupfilter function='member' level='[Level]' member='1' /></groupfilter>"),
        # medical_device_sales: the top 10 states by sales.
        _group("State Set", "<groupfilter count='10' end='top' function='end' units='records'>"
                            "<groupfilter direction='DESC' expression='SUM([Sales])' function='order'>"
                            "<groupfilter function='level-members' level='[State]' /></groupfilter></groupfilter>"),
        # superstore_business: a set action's target, saved empty.
        _group("Category Set", "<groupfilter function='empty-level' member='[Attrition]' />"),
        # A dashboard action's group: not a set.
        _group("Action (State)", "<groupfilter function='crossjoin'><groupfilter function='level-members' "
                                 "level='[State]' /></groupfilter>"),
    ])
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='HR' name='h'>"
        "<column datatype='string' name='[Attrition]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[State]' role='dimension' type='nominal' />"
        "<column datatype='integer' name='[Level]' role='dimension' type='ordinal' />"
        "<column datatype='real' name='[Sales]' role='measure' type='quantitative' />"
        f"{sets}</datasource></datasources></workbook>",
        encoding="utf-8",
    )
    return twb


def test_sets_become_boolean_calculated_columns(tmp_path):
    model = map_model(parse_workbook(load_workbook(_workbook(tmp_path))), MigrationReport()).model
    sets = {c.name: c for c in model.tables[0].columns if c.data_type.value == "boolean"}

    assert set(sets) == {"Attrition Set", "Not Low", "State Set", "Category Set"}
    assert sets["Attrition Set"].expression == "'HR'[Attrition] IN {\"Yes\"}"
    assert sets["Not Low"].expression == "NOT('HR'[Level] IN {1})"
    assert sets["Category Set"].expression == "FALSE()"
    assert sets["State Set"].expression == (
        "VAR __ranked = TOPN(10, GROUPBY('HR', 'HR'[State], \"@by\", SUMX(CURRENTGROUP(), 'HR'[Sales])), [@by], DESC)\n"
        "RETURN 'HR'[State] IN SELECTCOLUMNS(__ranked, \"@member\", 'HR'[State])"
    )
