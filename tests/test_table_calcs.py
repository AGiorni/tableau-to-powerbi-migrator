"""Table calculations: how the sheets compute them reaches the translation prompt."""

from __future__ import annotations

from t2pbi.ingest import load_workbook
from t2pbi.mapping.expression_translator import translate_calc, view_contexts
from t2pbi.mapping.model_mapper import map_model
from t2pbi.mapping.report import MigrationReport
from t2pbi.parse import parse_workbook


def _workbook(tmp_path, addressing: str, sort: str = ""):
    twb = tmp_path / "x.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Deals' name='d'>"
        "<column datatype='string' name='[Rep]' role='dimension' type='nominal' />"
        "<column datatype='string' name='[Stage]' role='dimension' type='nominal' />"
        "<column datatype='real' name='[Amount]' role='measure' type='quantitative' />"
        "<column caption='Rank' datatype='integer' name='[Calculation_1]' role='measure' type='ordinal'>"
        "<calculation class='tableau' formula='INDEX()' /></column>"
        "<column caption='Unused' datatype='integer' name='[Calculation_2]' role='measure' type='quantitative'>"
        "<calculation class='tableau' formula='RUNNING_SUM(SUM([Amount]))' /></column>"
        "</datasource></datasources><worksheets><worksheet name='Top'><table><view>"
        "<datasources><datasource name='d' /></datasources><datasource-dependencies datasource='d'>"
        "<column-instance column='[Calculation_1]' derivation='User' name='[usr:Calculation_1:ok]' pivot='key' "
        f"type='ordinal'>{addressing}</column-instance></datasource-dependencies>{sort}</view>"
        "<panes><pane><mark class='Text' /><encodings><text column='[d].[sum:Amount:qk]' /></encodings></pane></panes>"
        "<rows>([d].[usr:Calculation_1:ok] / [d].[none:Rep:nk])</rows><cols>[d].[none:Stage:nk]</cols>"
        "</table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    return workbook, map_model(workbook, MigrationReport()).model


def test_table_down_runs_along_the_rows_dimensions_in_the_sheets_sort(tmp_path):
    # Tableau writes the direction of travel: "Columns" is Table (down), along the Rows dimensions
    # (web_traffic's Top 5 headers, numbered 1-5 down the rows).
    sort = ("<shelf-sort-v2 dimension-to-sort='[d].[none:Rep:nk]' direction='DESC' "
            "measure-to-sort-by='[d].[sum:Amount:qk]' shelf='rows' />")
    workbook, model = _workbook(tmp_path, "<table-calc ordering-type='Columns' />", sort)

    assert [(a.column, a.ordering) for a in workbook.worksheets[0].table_calcs] == [("Calculation_1", "Columns")]
    contexts = view_contexts(workbook, model)
    assert set(contexts) == {"Calculation_1"}  # a table calculation no sheet shows gets none
    assert "along 'Deals'[Rep], ordered by SUM('Deals'[Amount]) descending" in contexts["Calculation_1"]


def test_compute_using_a_field_runs_along_that_field(tmp_path):
    workbook, model = _workbook(tmp_path, "<table-calc ordering-field='[d].[Stage]' ordering-type='Field' />")

    assert "along 'Deals'[Stage], in that order, ascending" in view_contexts(workbook, model)["Calculation_1"]


def test_the_view_context_is_sent_with_the_formula(tmp_path):
    workbook, model = _workbook(tmp_path, "<table-calc ordering-type='Rows' />")  # across: along Stage
    calc = workbook.datasources[0].calculated_fields[0]
    sent = []

    class Chat:
        def invoke(self, messages):
            sent.append(messages[1].content)
            return type("Reply", (), {"content": "1"})()

    translate_calc(calc, "Deals", "", Chat(), view_context=view_contexts(workbook, model)["Calculation_1"])
    assert "computes it along 'Deals'[Stage]" in sent[0]
