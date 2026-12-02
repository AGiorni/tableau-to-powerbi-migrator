"""A constant formula needs no translation: the model mapper writes the number itself."""

from __future__ import annotations

import pytest

from t2pbi.ingest import load_workbook
from t2pbi.mapping.model_mapper import constant_dax, map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook


@pytest.mark.parametrize(
    ("formula", "dax"),
    [("0", "0"), ("-1.5", "-1.5"), ("MIN(1)", "1"), ("avg( 0 )", "0"), ("ATTR(2)", "2"),
     ("SUM(1)", None), ("MIN([x])", None), ("1 + 1", None)],
)
def test_constant_dax(formula, dax):
    assert constant_dax(formula) == dax


def test_a_constant_measure_is_not_sent_for_translation(tmp_path):
    # hospitality "AVG(0)", a spacer typed on a shelf: the model once answered "0娱乐主管", and
    # every visual using it showed "Something's wrong with one or more fields".
    twb = tmp_path / "c.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Stays' name='d'>"
        "<column datatype='real' name='[Nights]' role='measure' type='quantitative' />"
        "<column caption='AVG(0)' datatype='real' name='[Calculation_1]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula='AVG(0)' /></column>"
        "</datasource></datasources><worksheets /></workbook>",
        encoding="utf-8",
    )
    result = map_model(parse_workbook(load_workbook(twb)), MigrationReport())

    measure = next(m for t in result.model.tables for m in t.measures if m.name == "AVG(0)")
    assert measure.expression == "0" and not result.pending_expressions
