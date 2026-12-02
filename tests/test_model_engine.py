"""The model engine's checks of DAX, with a stand-in engine: what is asked, and how errors are told."""

from __future__ import annotations

import asyncio
import re

from t2pbi.refine.model_files import ModelFiles
from t2pbi.refine.workspace import Workspace
from t2pbi.validate.model_engine import (
    Definition,
    check_definitions,
    definitions_query,
    engine_message,
    model_health,
)


class Engine:
    """Says a query is invalid when it mentions one of ``bad``; records every query."""

    def __init__(self, *bad: str) -> None:
        self.bad, self.queries = bad, []

    async def __call__(self, dax: str) -> str | None:
        self.queries.append(dax)
        wrong = next((b for b in self.bad if b in dax), None)
        if wrong is None:
            return None
        return ('dax_query_operations Validate: {"message":"DAX query validation failed: Query (3, 21) '
                f'The name \\u0027{wrong}\\u0027 isn\\u0027t a function.","operation":"Validate"}}')


def test_every_definition_is_defined_and_referenced():
    """The engine skips a defined column the query doesn't use, so each one is counted; a column
    the model already has (or a measure becoming a column) is checked under a stand-in name."""

    query = definitions_query([
        Definition("Orders", "Margin", "measure", "DIVIDE([Profit], [Sales])", in_model="measure"),
        Definition("Orders", "Order Month", "column", "DATE(YEAR('Orders'[Order Date]), 1, 1)"),
        Definition("Orders", "Order Profitable?", "column", "[Profit] > 0", in_model="measure"),
        Definition("Order's", "x]y", "measure", "1"),
    ])
    assert query == (
        "DEFINE\n"
        "\tMEASURE 'Orders'[Margin] = DIVIDE([Profit], [Sales])\n"
        "\tCOLUMN 'Orders'[Order Month] = DATE(YEAR('Orders'[Order Date]), 1, 1)\n"
        "\tCOLUMN 'Orders'[__t2pbi_check_2] = [Profit] > 0\n"
        "\tMEASURE 'Order''s'[x]]y] = 1\n"
        "EVALUATE ROW(\"v0\", 'Orders'[Margin], \"v1\", COUNTROWS(VALUES('Orders'[Order Month])), "
        "\"v2\", COUNTROWS(VALUES('Orders'[__t2pbi_check_2])), \"v3\", 'Order''s'[x]]y])"
    )


def test_one_query_when_all_is_well_and_each_wrong_object_named_otherwise():
    good = Definition("Orders", "Good", "measure", "SUM('Orders'[Sales])")
    bad = Definition("Orders", "Bad", "column", "BROKEN('Orders'[Sales])")

    engine = Engine("BROKEN")
    assert asyncio.run(check_definitions(engine, [good])) == [] and len(engine.queries) == 1
    assert asyncio.run(check_definitions(engine, [])) == [] and len(engine.queries) == 1  # nothing to ask

    engine = Engine("BROKEN")
    errors = asyncio.run(check_definitions(engine, [good, bad]))
    assert errors == ["column 'Bad' on table 'Orders': The name 'BROKEN' isn't a function."]
    assert len(engine.queries) == 3  # together, then each on its own


def test_measures_broken_in_the_model_are_named():
    engine = Engine("[Ratio]")
    broken = asyncio.run(model_health(engine, {"Sales total": "Orders", "Ratio": "Orders"}))
    assert broken == {"Ratio": "The name '[Ratio]' isn't a function."}
    assert asyncio.run(model_health(Engine(), {"Sales total": "Orders"})) == {}


def test_the_engines_words_are_taken_out_of_the_servers_json():
    text = 'dax_query_operations Execute: {"message":"failed","data":{"errorMessage":"Column \\u0027Nope\\u0027 cannot be found."}}'
    assert engine_message(text) == "Column 'Nope' cannot be found."
    assert engine_message("plain words") == "plain words"


def test_pending_definitions_are_the_changes_since_the_last_commit(tmp_path):
    """What the engine is asked about is what Desktop doesn't have yet: added or changed since the
    commit Desktop shows, with what the model has under each name."""

    project = tmp_path / "Book"
    tables = project / "Book.SemanticModel" / "definition" / "tables"
    tables.mkdir(parents=True)
    (project / "Book.pbip").write_text("{}", encoding="utf-8")
    (tables / "Orders.tmdl").write_text(
        "table Orders\n\n\tcolumn Profit\n\t\tdataType: double\n\t\tsourceColumn: Profit\n\n"
        "\tmeasure Kept = SUM(Orders[Profit])\n\n\tmeasure 'Order Profitable?' = SUM(Orders[Profit]) > 0\n",
        encoding="utf-8", newline="",
    )
    workspace = Workspace(project / "Book.pbip")
    workspace.init()
    model = ModelFiles(project)
    assert model.pending_definitions(workspace.committed) == []

    model.write_object("Orders", "column 'Order Profitable?' = Orders[Profit] > 0\n\tdataType: boolean")
    model.write_object("Orders", "measure Added = COUNTROWS(Orders)")
    assert model.pending_definitions(workspace.committed) == [
        Definition("Orders", "Order Profitable?", "column", "Orders[Profit] > 0", in_model="measure"),
        Definition("Orders", "Added", "measure", "COUNTROWS(Orders)"),
    ]
    assert re.search(r"COLUMN 'Orders'\[__t2pbi_check_0\]", definitions_query(model.pending_definitions(workspace.committed)))
