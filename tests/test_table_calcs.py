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


def test_a_qualified_column_instance_keeps_its_bare_name(tmp_path):
    # call_center: the count of a table is "[__tableau_internal_object_id__].[Calls.csv_F115]".
    twb = tmp_path / "q.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource name='d'>"
        "<column datatype='string' name='[Channel]' role='dimension' type='nominal' /></datasource></datasources>"
        "<worksheets><worksheet name='S'><table><view><datasources><datasource name='d' /></datasources>"
        "<datasource-dependencies datasource='d'><column-instance "
        "column='[__tableau_internal_object_id__].[Calls.csv_F115]' derivation='Count' "
        "name='[pcto:cnt:Calls.csv_F115:qk]' pivot='key' type='quantitative'>"
        "<table-calc ordering-type='Columns' type='PctTotal' /></column-instance></datasource-dependencies></view>"
        "<panes><pane><mark class='Bar' /></pane></panes><rows>[d].[none:Channel:nk]</rows><cols /></table>"
        "</worksheet></worksheets></workbook>",
        encoding="utf-8",
    )

    ws = parse_workbook(load_workbook(twb)).worksheets[0]
    assert [(a.column, a.ordering) for a in ws.table_calcs] == [("Calls.csv_F115", "Columns")]


def test_compute_using_a_field_runs_along_that_field(tmp_path):
    workbook, model = _workbook(tmp_path, "<table-calc ordering-field='[d].[Stage]' ordering-type='Field' />")

    assert "along 'Deals'[Stage], in that order, ascending" in view_contexts(workbook, model)["Calculation_1"]


def test_along_a_sorted_name_the_relation_holds_its_sort_column(tmp_path):
    # call_center "Top Day" = RANK(COUNT(..)) <= 1 along the weekdays: ranked over the weekday name
    # alone, each bar's Weekday Number filter left it ranked 1st, and every bar was highlighted.
    twb = tmp_path / "w.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Calls' name='d'>"
        "<column datatype='datetime' name='[When]' role='dimension' type='ordinal' />"
        "<column caption='Top Day' datatype='boolean' name='[Calculation_1]' role='measure' type='nominal'>"
        "<calculation class='tableau' formula='RANK(COUNT([When])) &lt;= 1' /></column>"
        "</datasource></datasources><worksheets><worksheet name='S'><table><view>"
        "<datasources><datasource name='d' /></datasources><datasource-dependencies datasource='d'>"
        "<column-instance column='[When]' derivation='Weekday' name='[wd:When:ok]' pivot='key' type='ordinal' />"
        "<column-instance column='[Calculation_1]' derivation='User' name='[usr:Calculation_1:nk]' pivot='key' "
        "type='nominal'><table-calc ordering-type='Columns' /></column-instance></datasource-dependencies></view>"
        "<panes><pane><mark class='Bar' /><encodings><color column='[d].[usr:Calculation_1:nk]' /></encodings>"
        "</pane></panes><rows>[d].[wd:When:ok]</rows><cols /></table></worksheet></worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    model = map_model(workbook, MigrationReport()).model

    context = view_contexts(workbook, model)["Calculation_1"]
    assert "along 'Calls'[When Weekday], 'Calls'[When Weekday Number], ordered by 'Calls'[When Weekday Number] " \
           "ascending (R = ALLSELECTED of all these columns: the model sorts 'Calls'[When Weekday] by " \
           "'Calls'[When Weekday Number], so a visual groups by both)" in context


def test_every_view_of_a_calculation_reaches_the_prompt(tmp_path):
    # hospitality "Top COUNT" highlights the top bar on 4 sheets, each along its own dimension:
    # the view left out of the prompt got no branch in the DAX, and its bars no highlight.
    dims = ["Room", "Channel", "Rate", "Status"]
    sheets = "".join(
        f"<worksheet name='S{d}'><table><view><datasources><datasource name='d' /></datasources>"
        "<datasource-dependencies datasource='d'><column-instance column='[Calculation_1]' derivation='User' "
        "name='[usr:Calculation_1:nk]' pivot='key' type='nominal'><table-calc ordering-type='Columns' />"
        "</column-instance></datasource-dependencies></view><panes><pane><mark class='Bar' /><encodings>"
        f"<color column='[d].[usr:Calculation_1:nk]' /></encodings></pane></panes><rows>[d].[none:{d}:nk]</rows>"
        "<cols /></table></worksheet>"
        for d in dims
    )
    twb = tmp_path / "v.twb"
    twb.write_text(
        "<?xml version='1.0' encoding='utf-8' ?><workbook><datasources><datasource caption='Stays' name='d'>"
        + "".join(f"<column datatype='string' name='[{d}]' role='dimension' type='nominal' />" for d in dims)
        + "<column datatype='real' name='[Nights]' role='measure' type='quantitative' />"
        "<column caption='Top' datatype='boolean' name='[Calculation_1]' role='measure' type='nominal'>"
        "<calculation class='tableau' formula='RANK(SUM([Nights])) &lt;= 1' /></column>"
        f"</datasource></datasources><worksheets>{sheets}</worksheets></workbook>",
        encoding="utf-8",
    )
    workbook = parse_workbook(load_workbook(twb))
    context = view_contexts(workbook, map_model(workbook, MigrationReport()).model)["Calculation_1"]

    assert all(f"along 'Stays'[{d}]" in context for d in dims)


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
