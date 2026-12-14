"""Tests for Tableau calc → DAX translation.

The helpers are tested directly; translation end to end runs through the migration graph. The
deterministic tests use a fake chat model so they run with no network or credentials. The live
test is skipped unless Azure OpenAI is configured via environment variables.
"""

from __future__ import annotations

import pytest

from t2pbi.config import load_azure_openai_config
from t2pbi.graph import MigrationContext, migrate
from t2pbi.llm import NoAnswerChat, build_chat_model
from t2pbi.mapping.expression_translator import (
    BLANK_RESPONSE_FEEDBACK,
    EMPTY_RESPONSE_FEEDBACK,
    check_dax,
    clean_dax,
    translate_calc,
)
from t2pbi.mapping.model_mapper import PARAMETERS_FOLDER, UNTRANSLATED_DAX
from t2pbi.mapping.report import IssueSeverity


def _by_formula(answers: dict[str, str]):
    """A chat reply that returns canned DAX for the first formula substring found, else BLANK()."""

    return lambda prompt: next((dax for needle, dax in answers.items() if needle in prompt), "BLANK()")


def _migrate(twb, out_dir, chat):
    return migrate(twb, out_dir, MigrationContext(chat_model=chat, run_output_validation=False))


def _calculations(result):
    """The measures translated from calculations (not the parameters', fixed at their value)."""

    return [m for m in result.model.tables[0].measures if m.display_folder != PARAMETERS_FOLDER]


def _expression_issues(result):
    return [i for i in result.report.issues if i.stage == "expression"]


def test_translate_updates_measures(superstore_twb, tmp_path, fake_chat):
    fake = fake_chat(
        _by_formula({
            "SUM([Profit]) / SUM([Sales])": "DIVIDE(SUM('Superstore'[Profit]), SUM('Superstore'[Sales]))",
            "{ FIXED [Customer Name]": "AVERAGEX(VALUES('Superstore'[Customer Name]), CALCULATE(SUM('Superstore'[Sales])))",
        })
    )

    result = _migrate(superstore_twb, tmp_path, fake)

    profit_ratio = next(m for m in result.model.tables[0].measures if m.name == "Profit Ratio")
    assert profit_ratio.expression == "DIVIDE(SUM('Superstore'[Profit]), SUM('Superstore'[Sales]))"
    # Successful translation clears the TODO description.
    assert profit_ratio.description is None
    # One call per field: both were accepted on the first pass.
    assert len(fake.prompts) == 2
    assert any(i.severity is IssueSeverity.INFO for i in _expression_issues(result))


def test_every_field_of_a_pass_starts_with_the_same_instructions_and_schema(superstore_twb, tmp_path):
    """Azure reads a request's start from its cache only when it is a whole message seen before:
    with the schema in each field's own message, web traffic's 232 calls paid for its 9,500 tokens
    every time (DEVLOG 2026-12-10). The schema is in the system message; only the field differs."""

    from types import SimpleNamespace

    class Keeps:
        def __init__(self) -> None:
            self.calls: list[list] = []

        def invoke(self, messages):
            self.calls.append(messages)
            return SimpleNamespace(content="BLANK()")

    chat = Keeps()
    _migrate(superstore_twb, tmp_path, chat)

    # Superstore's two calculations (a measure, a row-level column: two kinds of instructions), then
    # their repairs, in the same order.
    first_pass, repairs = chat.calls[:2], chat.calls[2:4]
    schema = {call[0].content.split("Model schema (tables and their columns):\n", 1)[1] for call in first_pass}
    assert len(schema) == 1 and "Superstore" in schema.pop()  # the same schema, at the end of the instructions
    fields = [call[-1].content for call in first_pass]
    assert all("Tableau formula:\n" in f and "Model schema" not in f for f in fields)
    assert [call[0].content for call in repairs] == [call[0].content for call in first_pass]  # starts the same
    assert all("previous attempt was invalid" in call[-1].content for call in repairs)


def test_a_model_that_never_answers_leaves_placeholders_and_errors(superstore_twb, tmp_path, mapped):
    result = _migrate(superstore_twb, tmp_path, NoAnswerChat())

    for measure in _calculations(result):
        assert measure.expression == UNTRANSLATED_DAX
    # The LLM is required, so an untranslated field is a failure to report, not a mode.
    issues = _expression_issues(result)
    assert len(issues) == len(mapped(superstore_twb).pending_expressions)
    assert all(i.severity is IssueSeverity.ERROR for i in issues)


def test_blank_response_flags_error(superstore_twb, tmp_path, mapped, fake_chat):
    fake = fake_chat("BLANK()")

    result = _migrate(superstore_twb, tmp_path, fake)

    for measure in _calculations(result):
        assert measure.expression == UNTRANSLATED_DAX
    issues = _expression_issues(result)
    assert all(i.severity is IssueSeverity.ERROR for i in issues)
    assert len(issues) == len(mapped(superstore_twb).pending_expressions)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SUM('T'[x])", "SUM('T'[x])"),
        ("```dax\nSUM('T'[x])\n```", "SUM('T'[x])"),
        ("```\nSUM('T'[x])\n```", "SUM('T'[x])"),
        ("Profit Ratio = DIVIDE([a],[b])", "DIVIDE([a],[b])"),
        ("'My Measure' = SUM('T'[x])", "SUM('T'[x])"),
        ("  SUM('T'[x])  ", "SUM('T'[x])"),
        # A boolean-returning expression must NOT have its leading token stripped.
        ("[a] = [b]", "[a] = [b]"),
        # A leading variable is DAX, not a measure-name prefix.
        ("VAR StageName = SELECTEDVALUE('T'[s])\nRETURN StageName", "VAR StageName = SELECTEDVALUE('T'[s])\nRETURN StageName"),
        ("var x = 1 RETURN x", "var x = 1 RETURN x"),
        (None, None),
        ("", None),
    ],
)
def test_clean_dax(raw, expected):
    assert clean_dax(raw) == expected


def test_check_dax(superstore_twb, mapped):
    model = mapped(superstore_twb).model

    assert check_dax(None, model).rejections == [EMPTY_RESPONSE_FEEDBACK]
    assert check_dax(UNTRANSLATED_DAX, model).rejections == [BLANK_RESPONSE_FEEDBACK]
    assert not check_dax("SUM('Superstore'[Sales]", model).accepted

    ok = check_dax("SUM('Superstore'[Sales])", model)
    assert ok.accepted and not ok.reference_warnings

    # Unknown references are a warning, never a rejection.
    unknown = check_dax("SUM('Superstore'[Profit])", model)
    assert unknown.accepted and unknown.reference_warnings


def _model_with_measure():
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIMeasure, PBIModel, PBITable

    return PBIModel(name="M", tables=[
        PBITable(name="Sales Data", columns=[
            PBIColumn(name="Amount", data_type=PBIDataType.DOUBLE, source_column="Amount")],
            measures=[PBIMeasure(name="Total Spend", expression="SUM('Sales Data'[Amount])")]),
        PBITable(name="Other", columns=[
            PBIColumn(name="Total Spend", data_type=PBIDataType.DOUBLE, source_column="x")]),
    ])


@pytest.mark.parametrize(
    ("dax", "expected"),
    [
        # spend_analytics: a measure the formula uses, written as a column.
        ("ISBLANK(MAX('Sales Data'[Total Spend]))", "ISBLANK([Total Spend])"),
        ("SELECTEDVALUE('Sales Data'[Total Spend]) < 1000", "[Total Spend] < 1000"),
        ("'Sales Data'[Total Spend] * 2", "[Total Spend] * 2"),
        # Real columns stay, even one named like the measure in another table.
        ("SUM('Sales Data'[Amount])", "SUM('Sales Data'[Amount])"),
        ("SUM('Other'[Total Spend])", "SUM('Other'[Total Spend])"),
        # A two-argument SELECTEDVALUE isn't a bare wrapper; the column ref is still fixed.
        ("SELECTEDVALUE('Sales Data'[Total Spend], 0)", "SELECTEDVALUE([Total Spend], 0)"),
        (None, None),
    ],
)
def test_measures_referenced_as_columns_are_fixed(dax, expected):
    from t2pbi.mapping.expression_translator import fix_measure_references

    assert fix_measure_references(dax, _model_with_measure()) == expected


def test_schema_context_lists_the_measures():
    from t2pbi.mapping.expression_translator import schema_context

    assert "Measures (already aggregated" in schema_context(_model_with_measure())
    assert "[Total Spend]" in schema_context(_model_with_measure()).splitlines()[-1]


def _model_for_cycles():
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIMeasure, PBIModel, PBITable

    return PBIModel(name="M", tables=[PBITable(name="T", columns=[
        PBIColumn(name="Amount", data_type=PBIDataType.DOUBLE, source_column="Amount"),
        PBIColumn(name="Doubled", data_type=PBIDataType.DOUBLE, source_column="", expression="'T'[Amount] * 2"),
    ], measures=[
        PBIMeasure(name="Total", expression="SUM('T'[Doubled])"),
        PBIMeasure(name="Avg", expression="BLANK()"),
        PBIMeasure(name="Ratio", expression="DIVIDE([Avg], [Total])"),
    ])])


@pytest.mark.parametrize(
    ("own", "dax", "cycle"),
    [
        # web_traffic: a measure written as a column of its own name.
        ("T::Avg", "SUMX('T', DIVIDE('T'[Avg], 'T'[Amount]))", ["Avg", "Avg"]),
        ("T::Avg", "[Avg] + 1", ["Avg", "Avg"]),
        ("T::Avg", "[Ratio] * 2", ["Avg", "Ratio", "Avg"]),  # through another measure
        ("T::Doubled", "'T'[Amount] + [Total]", ["Doubled", "Total", "Doubled"]),  # column -> measure -> column
        ("T::Avg", "AVERAGE('T'[Doubled]) + [Total]", None),
        (None, "[Avg]", None),
    ],
)
def test_circular_dependencies_are_rejected(own, dax, cycle):
    from t2pbi.mapping.expression_translator import dependency_cycle

    model = _model_for_cycles()
    check = check_dax(dax, model, own=own)
    if cycle is None:
        assert check.accepted
    else:
        assert dependency_cycle(own, dax, model) == cycle
        assert not check.accepted and "Circular dependency" in check.rejections[0]


@pytest.mark.parametrize(
    ("own", "dax", "rejected"),
    [
        # medical_device_sales: Desktop refused the model ("Issues were found").
        ("T::Doubled", ("VAR s = SUMMARIZE(ADDCOLUMNS(FILTER(ALL('T'), 'T'[Amount] > 0), \"m\", 1), [m], "
                        "\"t\", SUM('T'[Amount])) RETURN MAXX(s, [t])"), True),
        ("T::Doubled", "GROUPBY('T', 'T'[Amount])", True),
        # Iterating a named column's values is fine, and a measure may group its table.
        ("T::Doubled", "MAXX(ADDCOLUMNS(VALUES('T'[Amount]), \"x\", 1), [x])", False),
        ("T::Doubled", "CALCULATE(MAXX('T', 'T'[Amount]), ALL('T'))", False),
        ("T::Avg", "MAXX(SUMMARIZE('T', 'T'[Amount], \"t\", SUM('T'[Amount])), [t])", False),
    ],
)
def test_a_calculated_column_grouping_its_own_table_is_rejected(own, dax, rejected):
    check = check_dax(dax, _model_for_cycles(), own=own)

    assert check.accepted is not rejected
    assert rejected is any("groups its own table" in r for r in check.rejections)


@pytest.mark.parametrize(
    ("dax", "found"),
    [
        # spend_analytics: every visual using the measure said "Something's wrong with one or more fields".
        ("CALCULATE(DISTINCTCOUNT('T'[Amount]), KEEPFILTERS('T'[Amount] = [Total] - 1))", ["Total"]),
        ("CALCULATE(SUM('T'[Amount]), 'T'[Amount] >= [Avg], 'T'[Doubled] IN {1, 2})", ["Avg"]),
        ("CALCULATETABLE(VALUES('T'[Amount]), 'T'[Amount] = 'T'[Total])", ["Total"]),
        # Measures are fine in FILTER, in a variable, in the expression, and as a column's name.
        ("CALCULATE(SUM('T'[Amount]), FILTER('T', 'T'[Amount] = [Total]))", []),
        ("CALCULATE(SUM('T'[Amount]), KEEPFILTERS(FILTER(ALL('T'[Amount]), 'T'[Amount] > [Avg])))", []),
        ("VAR y = [Total] RETURN CALCULATE(SUM('T'[Amount]), 'T'[Amount] = y - 1)", []),
        ("CALCULATE([Total] * 2, ALL('T'), 'T'[Amount] = \"[Avg] = 1\")", []),
        ("[Total] = [Avg]", []),
    ],
)
def test_measures_in_calculate_true_false_filters_are_found(dax, found):
    from t2pbi.mapping.expression_translator import measures_in_filter_predicates

    model = _model_for_cycles()
    assert measures_in_filter_predicates(dax, model) == found
    assert check_dax(dax, model).accepted is not found


@pytest.mark.parametrize(
    ("own", "dax", "found"),
    [
        # superstore_business: SUM([Weekly Profits - Current]) lost its SUM; no visual showed data.
        ("T::Avg", "DIVIDE([Doubled] - [Amount], [Amount])", ["Doubled", "Amount"]),
        ("T::Avg", "COALESCE([Doubled], 0) + [Total]", ["Doubled"]),
        ("T::Avg", "SUM('T'[Doubled]) + [Total]", []),
        ("T::Avg", "SUMX(T[Amount], 1)", []),
        ('T::Avg', 'MAXX(ADDCOLUMNS(VALUES(\'T\'[Amount]), "Amount", 1), [Amount])', []),  # its own column
        ("T::Avg", 'IF([Total] > 0, "[Amount]")', []),  # inside a string
        ("T::Doubled", "[Amount] * 2", []),  # a calculated column has a current row
        (None, "[Amount]", []),
    ],
)
def test_bare_columns_in_a_measure_are_rejected(own, dax, found):
    from t2pbi.mapping.expression_translator import bare_columns_in_measure

    model = _model_for_cycles()
    assert (bare_columns_in_measure(own, dax, model) if own else []) == found
    assert check_dax(dax, model, own=own).accepted is not found


@pytest.mark.parametrize(
    ("dax", "rejected"),
    [
        # medical_device_sales: day 0 when the week starts on the last day of the previous month.
        ("DATE(YEAR('T'[d]), MONTH('T'[d]), DAY('T'[d]) - WEEKDAY('T'[d], 1) + 1)", True),
        ("VAR d = 'T'[d] RETURN IF(ISBLANK(d), BLANK(), DATE(YEAR(d), MONTH(d), DAY(d) - 6))", True),
        ("'T'[d] - WEEKDAY('T'[d], 1) + 1", False),
        # sales_summary: Excel's last day of the quarter, day 0 of the next month.
        ("DATE(YEAR('T'[d]), 3 * QUARTER('T'[d]) + 1, 0)", True),
        ("DATE(YEAR('T'[d]), 3 * QUARTER('T'[d]) + 1, 1) - 1", False),
        ("DATE(2020, 1, 10)", False),
        ("DATE(YEAR('T'[d]), MONTH('T'[d]), DAY('T'[d]))", False),
        ("DATE(YEAR('T'[d]), MONTH('T'[d]) - 1, 1)", False),  # month 0 is December before
        ("DATEDIFF('T'[d], 'T'[e], DAY) - 1", False),
    ],
)
def test_a_date_whose_day_falls_before_the_first_is_rejected(dax, rejected):
    from t2pbi.mapping.expression_translator import day_before_month_start

    assert day_before_month_start(dax) is rejected
    assert check_dax(dax, _model_for_cycles()).accepted is not rejected


@pytest.mark.parametrize(
    ("dax", "found"),
    [
        # spend_analytics: Desktop failed the measure ("Failed to resolve name 'SYNTAXERROR'").
        ("VAR Value = [Total] RETURN IF(Value < 1000, Value, Value / 1000)", ["Value"]),
        ("VAR date = MAX('T'[Amount]) VAR Text = \"x\" RETURN date", ["date", "Text"]),
        ("VAR T = [Total] RETURN T * 2", ["T"]),  # a table's name
        # Desktop accepts these function names as variables.
        ("VAR Year = 2020 VAR Index = 1 VAR Format = \"0\" RETURN Year + Index", []),
        ("VAR _value = [Total] VAR LifetimeValue = _value RETURN LifetimeValue", []),
        ("IF([Total] > 0, \"VAR Value = 1\", BLANK())", []),  # inside a string
    ],
)
def test_a_variable_named_as_a_dax_keyword_is_rejected(dax, found):
    from t2pbi.mapping.expression_translator import reserved_variable_names

    model = _model_for_cycles()
    assert reserved_variable_names(dax, model) == found
    assert check_dax(dax, model).accepted is not found


def test_tableaus_row_count_written_as_a_column_is_rejected():
    # call_center: COUNT([__tableau_internal_object_id__].[Call Center.csv_F115...]) translated as a
    # count of a column that doesn't exist; the measure and its line chart failed.
    from t2pbi.mapping.expression_translator import row_counts_as_columns

    model = _model_for_cycles()
    guid = "T_F1154899F47C48EEBF1470CAE84948C6"
    dax = f"VAR c = COUNT('T'[{guid}]) RETURN IF(c = MAXX(ALLSELECTED('T'[Amount]), CALCULATE(COUNT(T[{guid}]))), c)"
    assert row_counts_as_columns(dax, model) == [("T", guid)]
    check = check_dax(dax, model)
    assert not check.accepted and "COUNTROWS('T')" in check.rejections[0]
    assert check_dax("VAR c = COUNTROWS('T') RETURN c", model).accepted
    assert row_counts_as_columns("COUNT('T'[Amount])", model) == []


@pytest.mark.parametrize(
    ("dax", "found"),
    [
        ("0.0 ilaas", ["0.0 ilaas"]),  # spend_analytics: Tableau's AVG(0), and a stray word after it
        # medical: a VAR chain without RETURN
        ("VAR r = DIVIDE([a], [b]) IF(r < 0, r)", [") IF"]),
        ("[a] [b]", ["[a] [b]"]),
        ("SUM('T'[x]) 2", [") 2"]),
        # valid: keywords between operands, calls, comments, strings, qualified names
        ("VAR a = 1 VAR b = 2 RETURN (a + b) * 2", []),
        ("IF('T'[x] IN {1, 2}, \"yes\" & \"no\", BLANK()) // note", []),
        ("'T'[c] NOT IN {\"a\"} && T[d] = TRUE()", []),
        ("CALCULATE(SUM('T'[x]), ORDERBY('T'[d], ASC)) /* x y */", []),
        ("CONVERT(1.5e3, STRING)", []),
    ],
)
def test_two_operands_side_by_side_are_rejected(dax, found):
    from t2pbi.mapping.expression_translator import juxtaposed_operands

    assert juxtaposed_operands(dax) == found
    if found:
        check = check_dax(dax, _model_for_cycles())
        assert not check.accepted and any("RETURN <expression>" in r for r in check.rejections)


def _blended_model(related: bool):
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIModel, PBIRelationship, PBITable

    def table(name: str, datasource: str, *columns: str) -> PBITable:
        return PBITable(name=name, source_datasource=datasource, columns=[
            PBIColumn(name=c, data_type=PBIDataType.DATE_TIME, source_column=c) for c in columns])

    relationships = [PBIRelationship(name="r", from_table="Quota", from_column="Close Date",
                                     to_table="Salesforce", to_column="Close Date")] if related else []
    return PBIModel(name="M", tables=[table("Salesforce", "sf", "Close Date", "Today"),
                                      table("Quota", "q", "Close Date", "Today (Quota)", "Quota Quarter")],
                    relationships=relationships)


def test_related_needs_a_relationship_from_the_columns_table():
    # sales_summary: Quota and Salesforce are blended in Tableau, unrelated in the model.
    dax = "QUARTER('Quota'[Close Date]) = QUARTER(RELATED('Salesforce'[Today]))"
    assert not check_dax(dax, _blended_model(related=False), own="Quota::Quota Quarter").accepted
    assert check_dax(dax, _blended_model(related=True), own="Quota::Quota Quarter").accepted
    own = "QUARTER('Quota'[Close Date]) = QUARTER('Quota'[Today (Quota)])"
    assert check_dax(own, _blended_model(related=False), own="Quota::Quota Quarter").accepted


def test_a_name_two_datasources_show_differently_is_listed_per_table():
    from t2pbi.mapping.expression_translator import schema_context

    ambiguous = {"Calculation_25": {"sf": "Today", "q": "Today (Quota)"}}
    lines = schema_context(_blended_model(related=False), {"Calculation_25": "Today"}, ambiguous).splitlines()
    assert "[Calculation_25] -> [Today]" not in lines
    assert ("[Calculation_25] -> [Today] in a formula of 'Salesforce', "
            "[Today (Quota)] in a formula of 'Quota'") in lines


def test_a_text_column_switching_to_blank_is_typed():
    # web_traffic: the engine typed this SWITCH as Variant; the column held no data.
    from t2pbi.ir.powerbi_ir import PBIColumn, PBIDataType, PBIMeasure
    from t2pbi.mapping.expression_translator import typed_column_dax

    dax = 'SWITCH([Scope], "CM_vs_PM", BLANK(), "CM_vs_PY", "2017", BLANK())'
    text = PBIColumn(name="Period", data_type=PBIDataType.STRING, source_column="", expression="x")
    assert typed_column_dax(dax, text) == f"CONVERT({dax}, STRING)"
    assert typed_column_dax(f"CONVERT({dax}, STRING)", text) == f"CONVERT({dax}, STRING)"
    assert typed_column_dax('IF([x] > 0, "Y", "N")', text) == 'IF([x] > 0, "Y", "N")'
    number = PBIColumn(name="N", data_type=PBIDataType.INT64, source_column="", expression="x")
    assert typed_column_dax("SWITCH([s], 1, BLANK(), 2)", number) == "SWITCH([s], 1, BLANK(), 2)"
    assert typed_column_dax(dax, PBIMeasure(name="M", expression="x")) == dax


@pytest.mark.parametrize(
    ("own", "dax", "rejected"),
    [
        # spend_analytics: {fixed: min([Date])} kept the row's other filters; Desktop refused the model.
        ("T::Doubled", "CALCULATE(MIN('T'[Amount]), ALL('T'[Amount]))", True),
        ("T::Doubled", "CALCULATE(MIN('T'[Amount]), REMOVEFILTERS('T'[Amount]))", True),
        ("T::Doubled", "CALCULATE(MIN('T'[Amount]), ALL('T'))", False),
        ("T::Doubled", "CALCULATE(SUM('T'[Amount]), ALLEXCEPT('T', 'T'[Amount]))", False),
        ("T::Doubled", "'T'[Amount] * 2", False),
        # A measure has no row to transition from.
        ("T::Avg", "CALCULATE(MIN('T'[Amount]), ALL('T'[Amount]))", False),
    ],
)
def test_a_calculated_column_keeping_its_rows_filters_in_calculate_is_rejected(own, dax, rejected):
    check = check_dax(dax, _model_for_cycles(), own=own)

    assert check.accepted is not rejected
    assert rejected is any("CALCULATE filters every column of the current row" in r for r in check.rejections)


def test_a_self_referencing_translation_is_retried_with_the_reason(superstore_twb, tmp_path, fake_chat):
    # The first answer for Profit Ratio uses itself; the retry, sent the reason, doesn't.
    answers = iter(["DIVIDE([Profit Ratio], 2)", "DIVIDE(SUM('Superstore'[Sales]), 2)"])
    fake = fake_chat(lambda prompt: next(answers) if "SUM([Profit]) / SUM([Sales])" in prompt else "BLANK()")

    result = _migrate(superstore_twb, tmp_path, fake)

    ratio = next(m for m in result.model.tables[0].measures if m.name == "Profit Ratio")
    assert ratio.expression == "DIVIDE(SUM('Superstore'[Sales]), 2)"
    assert any("Circular dependency" in p for p in fake.prompts)


def test_translate_calc_degrades_on_provider_error(superstore_twb, mapped, fake_chat):
    calc = next(iter(mapped(superstore_twb).pending_expressions.values()))
    translation = translate_calc(calc, "Superstore", "", fake_chat(RuntimeError("provider down")))
    assert translation.dax is None
    assert translation.error == "RuntimeError: provider down"


def test_provider_error_reaches_the_report(superstore_twb, tmp_path, fake_chat):
    # Regression: a rejected call (here, a model refusing temperature=0) used to be reported as
    # "empty answer", hiding the real cause.
    refusal = ValueError("Error code: 400 - Unsupported value: 'temperature' does not support 0.0")
    result = _migrate(superstore_twb, tmp_path, fake_chat(refusal))

    errors = [i for i in _expression_issues(result) if i.severity is IssueSeverity.ERROR]
    assert errors and all("The model call failed: ValueError: Error code: 400" in i.detail for i in errors)


@pytest.mark.skipif(
    not load_azure_openai_config().is_configured,
    reason="Azure OpenAI not configured (set T2PBI_AZURE_OPENAI_ENDPOINT/DEPLOYMENT).",
)
def test_live_translation_smoke(superstore_twb, tmp_path):
    """Hits the real Azure OpenAI deployment when configured."""

    chat = build_chat_model()
    assert chat is not None

    result = _migrate(superstore_twb, tmp_path, chat)

    ratio = next(m for m in result.model.tables[0].measures if m.name == "Profit Ratio")
    # A plausible ratio translation should reference Sales and not be the placeholder.
    assert ratio.expression != UNTRANSLATED_DAX
    assert "Sales" in ratio.expression
