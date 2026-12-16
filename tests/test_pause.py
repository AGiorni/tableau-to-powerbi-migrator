"""A run's budget, and pausing and resuming it (the owner's decisions, 2026-12-14): the meter
prices every call; a run that spends its budget, or whose LLM stops answering, pauses between steps
with all its work saved, and goes on, or ends, as the user decides."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from t2pbi import control
from t2pbi.config import Prices
from t2pbi.graph import MigrationContext, migrate, nodes, resume
from t2pbi.graph.state import MigrationState
from t2pbi.llm import NoAnswerChat
from t2pbi.observe.budget import BudgetMeter
from t2pbi.refine.problems import RoundOutcome

PRICES = Prices(input=10.0, cached_input=1.0, output=10.0)  # per 1M tokens
DOLLAR = {"input_tokens": 100_000, "output_tokens": 0, "total_tokens": 100_000}  # one answer: $1.00


def _answer(usage: dict) -> LLMResult:
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(content="", usage_metadata=usage))]])


def _call(meter: BudgetMeter, step: str, usage: dict) -> None:
    run = uuid4()
    meter.on_chat_model_start({}, [], run_id=run, metadata={"checkpoint_ns": f"{step}:1"})
    meter.on_llm_end(_answer(usage), run_id=run)


def test_the_meter_prices_each_call_by_step_and_keeps_its_total_across_a_pause(tmp_path):
    path = tmp_path / ".t2pbi" / "spend.json"
    meter = BudgetMeter(PRICES, budget=2.0, path=path)
    _call(meter, "fix_round", DOLLAR)
    cached = {"input_tokens": 100_000, "output_tokens": 10_000, "total_tokens": 110_000,
              "input_token_details": {"cache_read": 100_000}}
    _call(meter, "judge_pages", cached)  # 0.10 cached + 0.10 output

    assert (meter.spent, meter.exceeded) == (1.2, False)
    _call(meter, "fix_round", DOLLAR)
    assert meter.exceeded
    assert "fix_round" in meter.describe() and "Spent 2.20 USD of a budget of 2.00 USD" in meter.describe()

    meter.add(3.0)
    again = BudgetMeter(PRICES, budget=99.0, path=path)  # a resumed run: the file's budget and total
    assert (again.spent, again.budget, again.exceeded) == (2.2, 5.0, False)
    assert [a["amount"] for a in json.loads(path.read_text(encoding="utf-8"))["added"]] == [2.0, 3.0]
    with pytest.raises(ValueError, match="needs the model's prices"):
        BudgetMeter(Prices(), budget=1.0)


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


def test_a_run_that_spends_its_budget_pauses_before_its_next_round_and_resumes(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """Round 1 spends $1 against a budget of $0.50: the round finishes (assessed, committed), and
    the run pauses before round 2, with what it cost. Given $5 more it goes on with round 2, in a
    Desktop opened again; nothing done before runs again."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]], usage=DOLLAR)
    meter = BudgetMeter(PRICES, budget=0.5, path=out / ".t2pbi" / "spend.json")
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, round_size=1, max_translation_attempts=1,
                               pausable=True, budget_meter=meter)

    paused = migrate(book1_sheets_twb, out, context)

    assert paused.paused is not None and paused.paused["reason"] == "budget"
    assert (paused.paused["resume_to"], paused.paused["finish_to"]) == ("plan_round", "finalize_refine")
    assert paused.paused["spent"] == 1.0 and paused.paused["spending"]["steps"]["fix_round"]["calls"] == 1
    assert len(chat.briefs) == 1  # round 2 didn't start
    opened = len(fake_desktop.opened)

    done = resume(out, context, {"action": "continue", "add_budget": 5.0})

    assert done.paused is None and done.pbip_path is not None
    assert len(chat.briefs) == 2  # round 2, and only it
    assert len(fake_desktop.opened) > opened  # reopened for round 2's assessment
    assert meter.budget == 5.5 and meter.spent == 2.0
    log = [i.message for i in done.report.issues if i.stage == "pause"]
    assert len(log) == 1 and "Decided: continue, +5.00 USD; the run goes on with plan_round" in log[0]
    brief = (out / "handover.md").read_text(encoding="utf-8")
    assert ("- **Paused 1 time(s):**\n  - The run has spent its budget (1.00 of 0.50 USD); decided: continue, +5.00 USD.\n"
            in brief)
    # Only the run's own steps are saved: the agent inside a round (a subgraph) isn't, or it would
    # save its whole conversation after every call (1.15 GB for one Book1 run, 15 Dec).
    with closing(sqlite3.connect(out / ".t2pbi" / "checkpoints.sqlite")) as db:
        namespaces = {ns for (ns,) in db.execute("select distinct checkpoint_ns from checkpoints")}
    assert namespaces == {""}


def test_a_paused_run_told_to_finish_ends_on_its_latest_sound_round(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"]], usage=DOLLAR)
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=3, round_size=1, max_translation_attempts=1,
                               pausable=True, budget_meter=BudgetMeter(PRICES, budget=0.5))
    assert migrate(book1_sheets_twb, out, context).paused is not None

    done = resume(out, context, {"action": "finish"})

    assert done.paused is None and len(chat.briefs) == 1
    assert (out / "handover.md").is_file() and (out / "problems.csv").is_file()
    assert any("Decided: finish; the run goes on with finalize_refine" in i.message for i in done.report.issues)


def test_an_llm_that_stops_answering_pauses_a_run_that_can_and_it_goes_on_when_resumed(
    superstore_twb, tmp_path, unavailable_chat,
):
    """In the first pass: the translator's calls get no answer, the breaker trips, and the run
    pauses before writing the project, saved. Resumed (here with a model that answers, if
    emptily: the service is back) it translates again and writes the project."""

    out = tmp_path / "out"
    context = MigrationContext(chat_model=unavailable_chat(answers=0), run_output_validation=False, pausable=True)

    paused = migrate(superstore_twb, out, context)

    assert paused.paused is not None and paused.paused["reason"] == "llm_lost" and paused.pbip_path is None
    assert paused.paused["resume_to"] == "translate_expressions"
    assert (out / ".t2pbi" / "checkpoints.sqlite").is_file()

    back = MigrationContext(chat_model=NoAnswerChat(), run_output_validation=False, pausable=True)
    done = resume(out, back, {"action": "continue"})

    assert done.paused is None and done.stopped is None and done.pbip_path is not None


def test_a_run_that_cant_pause_still_stops_without_the_llm(superstore_twb, tmp_path, unavailable_chat):
    result = migrate(superstore_twb, tmp_path, MigrationContext(chat_model=unavailable_chat(answers=0),
                                                                run_output_validation=False))
    assert result.stopped is not None and result.paused is None
    with pytest.raises(ValueError, match="pausable"):
        resume(tmp_path, MigrationContext(chat_model=NoAnswerChat()), {"action": "continue"})


def test_where_a_paused_run_goes_on_and_where_it_ends():
    base = MigrationState(input_path="x", out_dir="y")
    some = SimpleNamespace  # stand-ins for fields only their presence matters for
    cases = [
        (base.model_copy(update={"pending_expressions": {"T::m": some()}}), ("translate_expressions", "map_visuals")),
        (base.model_copy(update={"pages": [some()]}), ("map_visuals", "assemble")),
        (base.model_copy(update={"pbip_path": "p"}), ("open_desktop", "close_desktop")),
        (base.model_copy(update={"pbip_path": "p", "refine_baseline": "c", "round": 1,
                                 "rounds": [RoundOutcome(round=0), RoundOutcome(round=1)]}), ("plan_round", "finalize_refine")),
        (base.model_copy(update={"pbip_path": "p", "refine_baseline": "c", "round": 2,
                                 "rounds": [RoundOutcome(round=0), RoundOutcome(round=1)]}), ("sync_desktop", "finalize_refine")),
    ]
    for state, expected in cases:
        assert nodes._pause_points(state) == expected


class _AskForPauseIn(BaseCallbackHandler):
    """The user asking for a pause (the supervisor UI's button) while a step runs: at the first
    model call made in ``step``."""

    def __init__(self, out, step: str) -> None:
        self.out, self.step, self.asked = out, step, False

    def on_chat_model_start(self, serialized, messages, *, metadata=None, **kwargs) -> None:
        if not self.asked and ((metadata or {}).get("checkpoint_ns") or "").startswith(self.step):
            self.asked = True
            control.request_pause(self.out)


def test_a_run_asked_to_pause_pauses_at_its_next_stop_point_and_loses_nothing(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """Asked during round 1 (supervisor UI, 2026-12-15): the round finishes, and the run pauses
    before round 2, as a budget pause does. The request stays while it waits (the pause node runs
    again on resume and must give the same answer); answered, it is spent, and round 2 runs."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]])
    context = MigrationContext(chat_model=chat, refine=True, max_rounds=2, round_size=1, max_translation_attempts=1,
                               pausable=True, callbacks=(_AskForPauseIn(out, "fix_round"),))

    paused = migrate(book1_sheets_twb, out, context)

    assert paused.paused is not None and paused.paused["reason"] == "asked"
    assert paused.paused["detail"] == "Paused at your request."
    assert (paused.paused["resume_to"], paused.paused["finish_to"]) == ("plan_round", "finalize_refine")
    assert len(chat.briefs) == 1 and control.pause_requested(out)

    done = resume(out, context, {"action": "continue"})

    assert done.paused is None and len(chat.briefs) == 2 and not control.pause_requested(out)


def test_a_pause_is_due_when_asked_only_in_a_run_that_can_pause(tmp_path):
    state = MigrationState(input_path="x", out_dir=str(tmp_path))
    pausable = SimpleNamespace(context=SimpleNamespace(pausable=True, budget_meter=None))
    not_pausable = SimpleNamespace(context=SimpleNamespace(pausable=False, budget_meter=None))

    assert not nodes._pause_due(state, pausable)
    control.request_pause(tmp_path)
    assert nodes._pause_due(state, pausable) and not nodes._pause_due(state, not_pausable)
    control.clear_pause_request(tmp_path)
    assert not nodes._pause_due(state, pausable)


def test_a_new_run_forgets_a_stop_or_pause_asked_of_an_earlier_one(superstore_twb, tmp_path):
    out = tmp_path / "out"
    control.request_pause(out)
    control.request_stop(out)
    context = MigrationContext(chat_model=NoAnswerChat(), max_translation_attempts=1, pausable=True,
                               run_output_validation=False, use_desktop=False)

    done = migrate(superstore_twb, out, context)

    assert done.paused is None and not control.pause_requested(out)
    assert not (out / ".t2pbi" / control.STOP_REQUEST).exists()
