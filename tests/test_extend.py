"""More rounds for a run that finished (``t2pbi resume --more-rounds N``; the owner's request,
2026-12-15): it goes on from the round it ended on, works on the open problems first and then
retries the ones set aside, keeps the edits made to the project after it ended, and asks for
budget first if it has none left."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from t2pbi.config import Prices
from t2pbi.graph import MigrationContext, migrate, nodes, resume
from t2pbi.graph.pipeline import RunStatus, check_more_rounds, saved_run
from t2pbi.graph.state import Extension, MigrationState
from t2pbi.llm import NoAnswerChat
from t2pbi.observe.budget import BudgetMeter
from t2pbi.refine.problems import Problem, ProblemSource, rank

PRICES = Prices(input=10.0, cached_input=1.0, output=10.0)
DOLLAR = {"input_tokens": 100_000, "output_tokens": 0, "total_tokens": 100_000}  # one answer: $1.00


def _no_validators(monkeypatch) -> None:
    monkeypatch.setattr(nodes, "run_pbir_validation", lambda _path: None)
    monkeypatch.setattr(nodes.tmdl_cli, "run_tmdl_validation", lambda _path: None)
    monkeypatch.setattr(nodes, "validator_failures", lambda _path: {})
    monkeypatch.setattr(nodes, "report_errors", lambda _path: [])


def _context(chat, rounds: int, **more) -> MigrationContext:
    return MigrationContext(chat_model=chat, refine=True, max_rounds=rounds, round_size=1, max_translation_attempts=1,
                            pausable=True, **more)


def _state(out) -> MigrationState:
    return MigrationState.model_validate(saved_run(out).values)


def _log(out) -> list[str]:
    return subprocess.run(["git", "-C", str(out), "log", "--format=%s"], capture_output=True, text=True,
                          check=True).stdout.splitlines()


def test_a_finished_run_given_more_rounds_goes_on_from_where_it_ended(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """One round, finished; two more: rounds 2 and 3 run (only they), Desktop is opened for
    them, and the handover is written again, saying so."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"], ["NO CHANGE: round 3"]])
    assert migrate(book1_sheets_twb, out, _context(chat, 1)).paused is None
    assert saved_run(out).status is RunStatus.FINISHED and len(chat.briefs) == 1
    opened = len(fake_desktop.opened)

    done = resume(out, _context(chat, 3), {"action": "more_rounds", "rounds": 2})

    state = _state(out)
    assert done.paused is None and saved_run(out).status is RunStatus.FINISHED
    assert [r.round for r in state.rounds] == [0, 1, 2, 3] and len(chat.briefs) == 3
    assert len(fake_desktop.opened) > opened
    assert [(e.rounds, e.after_round, e.pending, e.kept) for e in state.extensions] == [(2, 1, False, None)]
    assert "- **Extended** after round 1: 2 more round(s) asked." in (out / "handover.md").read_text(encoding="utf-8")


def test_edits_made_after_the_run_ended_are_kept_before_the_agents(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]])
    assert migrate(book1_sheets_twb, out, _context(chat, 1)).paused is None
    pbip = next(out.glob("*.pbip"))
    pbip.write_text(pbip.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # someone saved it in Desktop

    resume(out, _context(chat, 2), {"action": "more_rounds", "rounds": 1})

    # its own commit (the agent changed nothing, so round 2 made none)
    assert _log(out)[0] == "Changes after round 1, not the agent's"
    state = _state(out)
    assert state.extensions[0].kept is not None and [r.round for r in state.rounds] == [0, 1, 2]
    assert "kept as commit" in (out / "handover.md").read_text(encoding="utf-8")


def test_an_extension_with_no_budget_left_asks_for_more_before_its_round(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """The run spent its budget in round 1 and finished (its last round). Given more rounds but no
    budget, it pauses before round 2; given budget there, it runs it."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]], usage=DOLLAR)
    meter = BudgetMeter(PRICES, budget=0.5, path=out / ".t2pbi" / "spend.json")
    assert migrate(book1_sheets_twb, out, _context(chat, 1, budget_meter=meter)).paused is None

    paused = resume(out, _context(chat, 2, budget_meter=meter), {"action": "more_rounds", "rounds": 1})

    assert paused.paused is not None and paused.paused["reason"] == "budget"
    assert (paused.paused["resume_to"], paused.paused["finish_to"]) == ("plan_round", "finalize_refine")
    assert len(chat.briefs) == 1

    done = resume(out, _context(chat, 2, budget_meter=meter), {"action": "continue", "add_budget": 2.0})

    assert done.paused is None and len(chat.briefs) == 2
    assert [r.round for r in _state(out).rounds] == [0, 1, 2]


def test_an_extension_cut_off_is_recovered_without_putting_the_files_back(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """The files the run ended with are from before the user's edits: recovering a cut-off
    extend_refine must not put them back."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"]])
    assert migrate(book1_sheets_twb, out, _context(chat, 1)).paused is None
    pbip = next(out.glob("*.pbip"))
    edited = pbip.read_text(encoding="utf-8") + "\n"
    pbip.write_text(edited, encoding="utf-8")
    original = nodes.extend_refine
    calls = {"n": 0}

    def extend_refine(state):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the machine went down in extend_refine")
        return original(state)

    monkeypatch.setattr(nodes, "extend_refine", extend_refine)
    with pytest.raises(RuntimeError, match="went down"):
        resume(out, _context(chat, 2), {"action": "more_rounds", "rounds": 1})
    assert saved_run(out).status is RunStatus.INTERRUPTED

    resume(out, _context(chat, 2), {"action": "continue"})

    assert calls["n"] == 2 and len(chat.briefs) == 2
    assert "Changes after round 1, not the agent's" in _log(out)
    note = next(i.message for i in _state(out).issues if i.stage == "recover")
    assert "files put back" not in note


def _problem(key: str, status: str = "open", actionable: bool = True, note: str = "") -> Problem:
    return Problem(key=key, source=ProblemSource.JUDGE, level="page", severity=2, status=status,
                   actionable=actionable, attempts=2 if status == "parked" else 0, note=note)


def test_extra_rounds_take_the_open_problems_first_then_the_ones_set_aside():
    """The owner's rule (2026-12-15): open problems first; once none is left, the set-aside ones
    the agent could still work on, back in the queue with a fresh count. A run never extended
    doesn't retry them."""

    runtime = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), refine=True, max_rounds=5, round_size=1))
    aside = _problem("p::aside", "parked", note="skipped: needs the source")
    beyond = _problem("p::beyond", "parked", actionable=False)
    state = MigrationState(input_path="x", out_dir="y", round=2, problems=[_problem("p::open"), aside, beyond],
                           extensions=[Extension(rounds=2, after_round=2, pending=False)])

    assert nodes.plan_round(state, runtime)["round_targets"] == ["p::open"]

    state = state.model_copy(update={"problems": [_problem("p::open", "resolved"), aside, beyond]})
    assert nodes.route_rounds(state, runtime) == "round"
    planned = nodes.plan_round(state, runtime)
    assert planned["round_targets"] == ["p::aside"]
    retried = next(p for p in planned["problems"] if p.key == "p::aside")
    assert (retried.status, retried.attempts, retried.note) == ("open", 0, "retried (was set aside: skipped: needs the source)")
    assert next(p for p in planned["problems"] if p.key == "p::beyond").status == "parked"  # the agent can't fix it
    assert planned["extensions"][-1].retried == ["p::aside"]

    never = state.model_copy(update={"extensions": []})
    assert nodes.route_rounds(never, runtime) == "done"
    assert nodes.plan_round(never, runtime)["round_targets"] == []


def test_more_rounds_only_for_a_finished_run_that_refined_and_has_work_left(
    book1_sheets_twb, tmp_path, monkeypatch, fake_desktop,
):
    _no_validators(monkeypatch)
    out = tmp_path / "out"
    first_pass = MigrationContext(chat_model=NoAnswerChat(), max_translation_attempts=1, pausable=True)
    assert migrate(book1_sheets_twb, out, first_pass).paused is None

    with pytest.raises(ValueError, match="didn't refine"):
        resume(out, first_pass, {"action": "more_rounds", "rounds": 2})

    pbip = next(out.glob("*.pbip"))
    nothing = MigrationState(input_path="x", out_dir="y", pbip_path=str(pbip), refine_baseline="abc",
                             problems=[_problem("p::done", "resolved"), _problem("p::beyond", "parked", actionable=False)])
    assert check_more_rounds(nothing) == "no problem is left that the agent could work on"
    assert check_more_rounds(nothing.model_copy(update={"problems": [_problem("p::open")]})) is None

    some = nothing.model_copy(update={"problems": [_problem("p::open"), *nothing.problems]})
    assert check_more_rounds(some, ["p::open"]) is None
    assert check_more_rounds(some, ["p::nope"]) == "no problem 'p::nope' is on the run's list"
    assert check_more_rounds(some, ["p::done"]) == "the problem 'p::done' is resolved"
    assert check_more_rounds(some, ["p::beyond"]) == "the agent can't change the cause of the problem 'p::beyond'"


def test_picked_problems_are_the_only_ones_the_extra_rounds_work_on(tmp_path):
    """The owner's decisions (2026-12-15): the rounds work on the picked problems only (one set
    aside goes back in the queue with a fresh count), and end once none of them is open, rounds
    left or not. A later extension without picks goes back to the usual order."""

    runtime = SimpleNamespace(context=MigrationContext(chat_model=NoAnswerChat(), refine=True, max_rounds=9, round_size=5))
    pbip = tmp_path / "x.pbip"
    pbip.write_text("{}", encoding="utf-8")
    aside = _problem("p::aside", "parked", note="not resolved in 2 rounds")
    state = MigrationState(input_path="x", out_dir=str(tmp_path), pbip_path=str(pbip), round=3,
                           problems=[_problem("p::open a"), _problem("p::open b"), aside, _problem("p::other", "parked")],
                           extend=Extension(rounds=3, after_round=3, problems=["p::open b", "p::aside"]))

    extended = nodes.extend_refine(state)

    now = {p.key: p for p in extended["problems"]}
    assert (now["p::aside"].status, now["p::aside"].attempts, now["p::aside"].note) == (
        "open", 0, "picked for more rounds (was set aside: not resolved in 2 rounds)")
    assert now["p::other"].status == "parked" and extended["extensions"][-1].retried == ["p::aside"]
    assert "only on the 2 problem(s) picked" in extended["issues"][0].message
    state = state.model_copy(update={k: extended[k] for k in ("problems", "extensions", "extend")})
    assert nodes.route_after_extend(state, runtime) == "round"
    assert nodes.plan_round(state, runtime)["round_targets"] == ["p::aside", "p::open b"]  # not "p::open a"

    over = {"p::open b": "resolved", "p::aside": "parked"}  # each pick resolved or set aside again
    state = state.model_copy(update={"problems": [p.model_copy(update={"status": over[p.key]}) if p.key in over else p
                                                  for p in state.problems]})
    assert nodes.route_rounds(state, runtime) == "done"  # though "p::open a" is open and rounds are left

    later = state.model_copy(update={"extensions": [*state.extensions, Extension(rounds=1, after_round=5, pending=False)]})
    assert nodes.route_rounds(later, runtime) == "round"
    assert nodes.plan_round(later, runtime)["round_targets"] == ["p::open a"]


def test_more_rounds_on_one_picked_problem_end_once_it_is_set_aside(
    book1_sheets_twb, tmp_path, monkeypatch, scripted_agent_chat, fake_desktop,
):
    """Three more rounds on one problem the agent doesn't fix: it is targeted twice, set aside,
    and the run ends there, its third round unused."""

    _no_validators(monkeypatch)
    out = tmp_path / "out"
    chat = scripted_agent_chat(scripts=[["NO CHANGE: round 1"], ["NO CHANGE: round 2"], ["NO CHANGE: round 3"]])
    assert migrate(book1_sheets_twb, out, _context(chat, 1)).paused is None
    ranked = rank(_state(out).problems)  # untranslated calculations: unchanged by an agent that changes nothing
    pick = ranked[1].key  # not round 1's: no attempt yet

    resume(out, _context(chat, 4), {"action": "more_rounds", "rounds": 3, "problems": [pick]})

    state = _state(out)
    assert [(r.round, r.targets) for r in state.rounds[2:]] == [(2, [pick]), (3, [pick])]
    assert next(p for p in state.problems if p.key == pick).status == "parked"
    assert any(p.status == "open" and p.actionable for p in state.problems)  # left alone: not picked
    assert state.extensions[-1].problems == [pick]
    handover = (out / "handover.md").read_text(encoding="utf-8")
    assert "- **Extended** after round 1: 3 more round(s) asked, only on the 1 problem(s) picked." in handover
