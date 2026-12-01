"""Row-level Tableau calculations become calculated columns; aggregate ones stay measures."""

from __future__ import annotations

from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

import pytest

from t2pbi.emit.tmdl_writer import render_semantic_model
from t2pbi.graph import MigrationContext, migrate
from t2pbi.ingest import load_workbook
from t2pbi.mapping.expression_translator import translate_calc
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook

_FORMULAS = {
    "Is Won": "IF [Stage] = 'Won' THEN 1 ELSE 0 END",
    "Win Rate": "SUM([Calculation_1]) / COUNT([Stage])",  # aggregates Is Won
    "Won Amount": "[Calculation_1] * [Amount]",  # row-level through Is Won
    "Larger": "MAX([Amount], 100)",  # two arguments: a comparison, per row
    "Top Amount": "MAX([Amount])",
    "Per Stage": "{FIXED [Stage] : SUM([Amount])}",
    "Included": "{INCLUDE [Stage] : SUM([Amount])}",
    "Rank": "INDEX()",
    "Quoted": "// SUM( in a comment\n[Stage] + \"SUM(\"",
    "Uses Win Rate": "[Calculation_2] > 0.5",
}


def _workbook(tmp_path):
    calcs = "".join(
        f"<column caption={quoteattr(name)} datatype='real' name='[Calculation_{i}]' role='measure' type='quantitative'>"
        f"<calculation class='tableau' formula={quoteattr(formula)} /></column>"
        for i, (name, formula) in enumerate(_FORMULAS.items(), start=1)
    )
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Deals' name='d'>"
        "<column datatype='string' name='[Stage]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Amount]' role='measure' type='quantitative' />"
        f"{calcs}</datasource></datasources></workbook>",
        encoding="utf-8",
    )
    return twb


def test_calculations_are_classified_by_their_formula(tmp_path):
    workbook = parse_workbook(load_workbook(_workbook(tmp_path)))
    row_level = {c.display_name for c in workbook.datasources[0].calculated_fields if c.row_level}
    assert row_level == {"Is Won", "Won Amount", "Larger", "Per Stage", "Quoted"}


def test_copied_datasources_are_each_classified(tmp_path):
    """A copied datasource keeps its calculations' internal names: each copy is row-level too,
    not only the last one parsed (account_management's "OEM?" stayed a measure in one)."""

    datasource = (
        "<datasource caption={caption} name={name}>"
        "<column datatype='string' name='[Product]' role='dimension' type='nominal' />"
        "<column caption='OEM?' datatype='boolean' name='[Calculation_1]' role='dimension' type='nominal'>"
        "<calculation class='tableau' formula='CONTAINS([Product],&quot;OEM&quot;)' /></column>"
        "</datasource>"
    )
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources>"
        + datasource.format(caption="'Brown'", name="'b'")
        + datasource.format(caption="'Green'", name="'g'")
        + "</datasources></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    assert [c.row_level for ds in workbook.datasources for c in ds.calculated_fields] == [True, True]


def test_row_level_calculations_become_calculated_columns(tmp_path):
    result = map_model(parse_workbook(load_workbook(_workbook(tmp_path))), MigrationReport())
    table = result.model.tables[0]

    columns = {c.name: c for c in table.columns if c.expression is not None}
    assert set(columns) == {"Is Won", "Won Amount", "Larger", "Per Stage", "Quoted"}
    assert {m.name for m in table.measures} == {"Win Rate", "Top Amount", "Included", "Rank", "Uses Win Rate"}
    # Aggregated on a shelf like the Tableau field (a real measure-role calc sums).
    assert columns["Is Won"].summarize_by.value == "sum"
    # Both kinds wait for the expression stage under the same key.
    assert {"Deals::Is Won", "Deals::Win Rate"} <= set(result.pending_expressions)
    # Calculated columns aren't loaded: the partition only reads the source columns.
    tmdl = render_semantic_model(result.model)["tables/Deals.tmdl"]
    assert "column 'Is Won' = BLANK()" in tmdl
    assert "/// TODO: translate from Tableau calc: IF [Stage] = 'Won' THEN 1 ELSE 0 END" in tmdl


@pytest.mark.parametrize(("name", "dax"), [("Is Won", "1"), ("Win Rate", "2")])
def test_translated_dax_reaches_columns_and_measures(tmp_path, fake_chat, name, dax):
    chat = fake_chat(lambda prompt: "1" if "THEN 1 ELSE 0" in prompt else "2")
    result = migrate(_workbook(tmp_path), tmp_path / "out", MigrationContext(chat_model=chat, run_output_validation=False))
    table = result.model.tables[0]
    target = next(x for x in [*table.columns, *table.measures] if x.name == name)
    assert (target.expression, target.description) == (dax, None)


def test_row_level_calculations_get_the_calculated_column_prompt(tmp_path):
    calcs = {c.display_name: c for c in parse_workbook(load_workbook(_workbook(tmp_path))).datasources[0].calculated_fields}
    systems = []

    class Chat:
        def invoke(self, messages):
            systems.append(messages[0].content)
            return SimpleNamespace(content="1")

    translate_calc(calcs["Is Won"], "Deals", "", Chat())
    translate_calc(calcs["Win Rate"], "Deals", "", Chat())
    assert "calculated column" in systems[0] and "measure expression" in systems[1]
