"""Hidden Tableau columns: loaded (hidden) when a calculation or group uses them, else left out."""

from __future__ import annotations

from t2pbi.ingest import load_workbook
from t2pbi.mapping.expression_translator import schema_context
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook


def _model(tmp_path):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Deals' name='d'>"
        "<column datatype='real' name='[Amount]' role='measure' type='quantitative' />"
        # materialised in the extract from a calculation since deleted: hidden, no caption
        "<column datatype='real' hidden='true' name='[Calculation_9]' role='measure' type='quantitative' />"
        "<column datatype='string' hidden='true' name='[Unused]' role='dimension' type='nominal' />"
        "<column caption='Shown' datatype='real' name='[Calculation_1]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula=\"IF [Amount] > 0 THEN [Amount] ELSE [Calculation_9] END\" />"
        "</column></datasource></datasources></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    return map_model(workbook, MigrationReport()).model


def test_a_hidden_column_a_calculation_reads_is_loaded_hidden(tmp_path):
    model = _model(tmp_path)
    columns = {c.name: c for c in model.tables[0].columns}
    assert columns["Calculation_9"].is_hidden
    assert not columns["Amount"].is_hidden
    assert "Unused" not in columns  # hidden and used by nothing: still left out
    assert "[Calculation_9]" in schema_context(model)  # so the translation can reference it
