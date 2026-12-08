"""Watching Desktop's model engine while pages are captured: which report queries run, when each
started and ended, and which page's visual each one comes from (DEVLOG 2026-12-08)."""

from __future__ import annotations

from t2pbi.desktop.engine import QueryLog, belongs, query_references, visual_fields, visual_of
from t2pbi.desktop.modeling import EngineQuery, report_queries_running
from t2pbi.fidelity.project import Visual


def _ref(kind: str, table: str, name: str) -> dict:
    return {kind: {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}


def test_a_querys_references_are_read_quoted_or_not():
    text = ("DEFINE VAR __f = TREATAS({\"West\"}, 'Sales ''25'[Region]) EVALUATE SUMMARIZECOLUMNS("
            "Orders[Order Date], \"v\", 'Orders'[Profit [%]]], [Slow D])")

    assert query_references(text) == {
        ("sales '25", "region"), ("orders", "order date"), ("orders", "profit [%]"), ("", "slow d"),
    }


def test_the_fields_of_a_visual_are_its_measures_and_columns():
    visual = Visual(name="v", visual_type="lineChart", title="Profit", roles={
        "Y": [_ref("Measure", "Orders", "profit ratio"),
              {"Aggregation": {"Expression": _ref("Column", "Orders", "Sales"), "Function": 0}}],
        "Category": [{"HierarchyLevel": {"Expression": {"Hierarchy": {
            "Expression": {"SourceRef": {"Entity": "Orders"}}, "Hierarchy": "Order Date Hierarchy"}}, "Level": "Year"}}],
    })

    fields = visual_fields(visual)

    assert fields.label == "Profit" and fields.measures == {("orders", "profit ratio")}
    assert fields.columns == {("orders", "sales"), ("orders", "year")}


def test_a_query_belongs_to_the_page_whose_visual_names_its_fields():
    card = visual_fields(Visual(name="c", visual_type="card", title="Sixty", roles={"Values": [_ref("Measure", "Orders", "Slow C")]}))
    slicer = visual_fields(Visual(name="s", visual_type="slicer", title=None, roles={"Values": [_ref("Column", "Orders", "Region")]}))
    filtered = query_references("EVALUATE CALCULATETABLE(ROW(\"v\", 'Orders'[Slow C]), 'Orders'[Region] = \"West\")")

    assert belongs(filtered, [card, slicer]) and visual_of(filtered, [slicer, card]) is card  # measures first
    assert not belongs(query_references("EVALUATE ROW(\"v\", 'Orders'[Slow E])"), [card, slicer])  # another page's
    assert belongs(query_references("EVALUATE ROW(\"v\", [Slow C])"), [card])  # unqualified: by name


def test_the_log_follows_each_query_from_start_to_end():
    log = QueryLog()
    slow = EngineQuery("73", 1.5, "EVALUATE ROW(\"v\", 'Orders'[Slow C])")

    log.update(10.0, [slow])
    log.update(12.1, [EngineQuery("73", 3.7, slow.text)])  # the same query: its start agrees within the jitter
    log.update(14.0, [])
    assert len(log.lives) == 1
    life = log.lives[0]
    assert (round(life.started, 1), life.elapsed, life.ended) == (8.5, 3.7, True)

    log.update(30.0, [EngineQuery("73", 0.5, slow.text)])  # Desktop sent it again by itself: a new life
    assert len(log.lives) == 2 and log.running() == [log.lives[1]]


def test_the_engine_runs_report_queries_on_active_sessions_only():
    """The DMV rows of the probe: Desktop's trace subscriptions are always running, the poll itself
    is a DMV query; a visual's DAX query counts while its session is active."""

    subscribe = '<Subscribe xmlns="http://schemas.microsoft.com/analysisservices/2003/engine">'
    query = "EVALUATE\r\n\tROW(\r\n\t\"Slow_D\", 'Orders'[Slow D]\r\n)"
    commands = [
        {"SESSION_SPID": "10", "COMMAND_ELAPSED_TIME_MS": "40842", "COMMAND_TEXT": subscribe},
        {"SESSION_SPID": "73", "COMMAND_ELAPSED_TIME_MS": "1670", "COMMAND_TEXT": query},
        {"SESSION_SPID": "41", "COMMAND_ELAPSED_TIME_MS": "0", "COMMAND_TEXT": query},
        {"SESSION_SPID": "56", "COMMAND_ELAPSED_TIME_MS": "3",
         "COMMAND_TEXT": "SELECT SESSION_SPID FROM $SYSTEM.DISCOVER_COMMANDS"},
        {"SESSION_SPID": "37", "COMMAND_ELAPSED_TIME_MS": "0", "COMMAND_TEXT": ""},
    ]
    sessions = [{"SESSION_SPID": spid, "SESSION_STATUS": "1"} for spid in ("10", "73", "56", "37")]
    sessions += [{"SESSION_SPID": "41", "SESSION_STATUS": "0"}]

    assert report_queries_running(sessions, commands) == [EngineQuery("73", 1.67, query)]
    done = [dict(row, SESSION_STATUS="0") if row["SESSION_SPID"] == "73" else row for row in sessions]
    assert report_queries_running(done, commands) == []
