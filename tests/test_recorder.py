"""The run recorder (observe.recorder): steps and their phases, model and tool calls, tokens and
cost, and every LLM failure, as the callbacks of a run deliver them."""

from __future__ import annotations

import logging
from uuid import uuid4

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from t2pbi.config import Prices
from t2pbi.llm.events import UNUSABLE
from t2pbi.observe.recorder import RunRecorder, cost
from t2pbi.observe.usage import Usage

USAGE = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
         "input_token_details": {"cache_read": 400}, "output_token_details": {"reasoning": 150}}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _answer(invalid: list | None = None) -> LLMResult:
    message = AIMessage(content="", usage_metadata=USAGE, invalid_tool_calls=invalid or [])
    return LLMResult(generations=[[ChatGeneration(message=message)]])


def _step(recorder: RunRecorder, clock: Clock, name: str, inputs: dict, seconds: float, body=None) -> None:
    run = uuid4()
    recorder.on_chain_start({}, inputs, run_id=run, metadata={"langgraph_node": name}, name=name)
    if body:
        body()
    clock.now += seconds
    recorder.on_chain_end({}, run_id=run)


def test_steps_are_timed_by_phase_and_calls_by_step():
    clock = Clock()
    recorder = RunRecorder(clock)
    ns = {"checkpoint_ns": "judge_pages:1"}

    def two_judge_calls_in_parallel():
        a, b = uuid4(), uuid4()
        recorder.on_chat_model_start({}, [], run_id=a, metadata=ns)
        recorder.on_chat_model_start({}, [], run_id=b, metadata=ns)
        clock.now += 30
        recorder.on_llm_end(_answer(), run_id=b)  # answers come back in any order
        clock.now += 10
        recorder.on_llm_end(_answer(), run_id=a)

    def a_tool_call():
        tool = uuid4()
        recorder.on_tool_start({"name": "read_visual"}, "", run_id=tool, metadata={"checkpoint_ns": "fix_round:1"})
        clock.now += 2
        recorder.on_tool_end("ok", run_id=tool)

    _step(recorder, clock, "ingest", {"round": 0}, 1)
    _step(recorder, clock, "judge_pages", {"round": 0}, 5, two_judge_calls_in_parallel)
    _step(recorder, clock, "plan_round", {"round": 0}, 1)
    _step(recorder, clock, "fix_round", {"round": 1}, 60, a_tool_call)

    summary = recorder.summary()

    assert set(summary["phases"]) == {"first pass", "first assessment", "round 1"}
    assert summary["phases"]["first assessment"]["steps"] == {"judge_pages": 45.0}
    assert summary["phases"]["round 1"]["seconds"] == 63.0  # plan_round starts round 1
    assert summary["activity"]["visual judge (LLM)"] == 45.0
    judge = summary["llm"]["by_step"]["judge_pages"]
    assert (judge["calls"], judge["seconds"]) == (2, 70.0)  # 40 s and 30 s, matched by run id
    assert summary["llm"]["usage"] == {"input": 2000, "cached": 800, "output": 400, "reasoning": 300}
    assert summary["tools"] == {"read_visual": {"calls": 1, "failed": 0, "seconds": 2.0}}
    assert summary["llm"]["cost"] is None  # no prices: tokens only
    assert summary["health"]["clean"]


def test_every_llm_failure_is_listed():
    """A failed call, an attempt the client retried, an answer a step couldn't use, a tool call
    with arguments that aren't JSON: each is in the health summary, with its step and phase."""

    clock = Clock()
    with RunRecorder(clock) as recorder:
        ns = {"checkpoint_ns": "fix_round:1"}

        def failures():
            failed = uuid4()
            recorder.on_chat_model_start({}, [], run_id=failed, metadata=ns)
            client = logging.getLogger("openai._base_client")
            client.debug("Encountered a timeout exception: %s", "ReadTimeout")
            client.info("Retrying request in %f seconds (retry %i of %s)", 0.5, 1, 2)
            from langchain_core.exceptions import ModelTimeoutError

            recorder.on_llm_error(ModelTimeoutError("Request timed out."), run_id=failed)
            answered = uuid4()
            recorder.on_chat_model_start({}, [], run_id=answered, metadata=ns)
            recorder.on_llm_end(_answer(invalid=[{"name": "write_visual", "args": "{", "id": "c"}]), run_id=answered)
            recorder.on_custom_event(UNUSABLE, {"where": "agent: round 1", "why": "its run ended early"},
                                     run_id=uuid4(), metadata=ns)

        _step(recorder, clock, "fix_round", {"round": 1}, 10, failures)

    health = recorder.summary()["health"]
    assert (health["failed_calls"], health["retried_attempts"], health["unusable_answers"],
            health["invalid_tool_calls"]) == (1, 1, 1, 1) and not health["clean"]
    retried = next(f for f in health["failures"] if f["kind"] == "retried attempt")
    assert "retry 1 of 2" in retried["what"] and "timeout exception: ReadTimeout" in retried["what"]
    assert {(f["step"], f["phase"]) for f in health["failures"]} == {("fix_round", "round 1")}
    assert not logging.getLogger("openai._base_client").handlers  # let go after the run


def test_a_run_shows_every_llm_failure_and_goes_on(book1_sheets_twb, tmp_path):
    """One call with no answer (not two in a row: the run goes on), then empty answers: the
    translator leaves its calculations BLANK(). The recorder, the live log and the report each
    show both (the owner's call, 2026-12-09: never silent)."""

    import io

    from langchain_core.exceptions import ModelTimeoutError
    from langchain_core.language_models import BaseChatModel
    from langchain_core.outputs import ChatResult

    from t2pbi.graph import MigrationContext, migrate
    from t2pbi.observe import LiveLog
    from t2pbi.observe.run_report import costs_markdown, health_console

    class FailsOnce(BaseChatModel):
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "fails-once"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
            self.calls += 1
            if self.calls == 1:
                raise ModelTimeoutError("Request timed out.")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])

    out = io.StringIO()
    with RunRecorder() as recorder:
        context = MigrationContext(chat_model=FailsOnce(), run_output_validation=False, use_desktop=False,
                                   max_translation_attempts=1, callbacks=(LiveLog(stream=out), recorder))
        result = migrate(book1_sheets_twb, tmp_path, context)

    summary = recorder.summary()
    health = summary["health"]
    assert result.stopped is None and result.pbip_path is not None  # one failure doesn't stop the run
    assert health["failed_calls"] == 1 and health["unusable_answers"] == 4 and not health["clean"]
    blank = [f["what"] for f in health["failures"] if f["kind"] == "unusable answer"]
    assert all(w.startswith("translator: ") and "left BLANK() after 1 attempt(s)" in w for w in blank)
    assert "! LLM: translator: profit ratio: left BLANK()" in out.getvalue()
    assert "model call failed: ModelTimeoutError: Request timed out." in out.getvalue()
    assert "LLM PROBLEMS - 1 failed call(s), 0 retried attempt(s), 4 unusable answer(s)" in health_console("Book1", summary)
    assert "**LLM PROBLEMS:**" in costs_markdown("Book1", summary, "test")


def test_the_cost_estimate_needs_prices():
    usage = Usage(input=1_000_000, cached=400_000, output=100_000, reasoning=60_000)

    assert cost(usage, None) is None and cost(usage, Prices()) is None
    assert cost(usage, Prices(input=2.0, cached_input=0.5, output=8.0)) == 0.6 * 2 + 0.4 * 0.5 + 0.1 * 8
    assert cost(usage, Prices(input=2.0, output=8.0)) == 1.0 * 2 + 0.1 * 8  # cached at the input price


def test_the_record_is_written_as_it_happens_and_a_resumed_run_adds_a_session(tmp_path):
    """The live event log the supervisor UI reads (2026-12-15): each step, call, tool call and
    failure is a line as soon as it happens; a resumed run appends under the next session."""

    import json

    events = tmp_path / ".t2pbi" / "events.jsonl"
    clock = Clock()

    def lines() -> list[dict]:
        return [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]

    with RunRecorder(clock, events=events) as recorder:
        assert [e["kind"] for e in lines()] == ["session"]

        def agent() -> None:
            call, tool = uuid4(), uuid4()
            recorder.on_chat_model_start({}, [], run_id=call, metadata={"checkpoint_ns": "fix_round:1"})
            assert lines()[-1]["kind"] == "step"  # nothing for a call until it ends
            clock.now += 2
            recorder.on_llm_end(_answer(), run_id=call)
            assert lines()[-1]["kind"] == "call" and lines()[-1]["usage"]["input"] == 1000
            recorder.on_tool_start({"name": "write_file"}, "", run_id=tool, metadata={"checkpoint_ns": "fix_round:1"},
                                   inputs={"path": "a.json", "content": "x" * 500})
            recorder.on_tool_error(ValueError("no such file"), run_id=tool)

        _step(recorder, clock, "fix_round", {"round": 1}, 5, agent)

    first = lines()
    assert [(e["kind"], e.get("state")) for e in first] == [
        ("session", "start"), ("step", "start"), ("call", None), ("tool", None), ("step", "end"), ("session", "end")]
    step_end, tool = first[4], first[3]
    assert (step_end["step"], step_end["phase"], step_end["seconds"]) == ("fix_round", "round 1", 7.0)
    assert tool["tool"] == "write_file" and tool["error"] == "ValueError: no such file" and len(tool["args"]) <= 160
    assert {e["session"] for e in first} == {1} and all(e["at"] for e in first)

    with RunRecorder(Clock(), events=events) as again:
        again._fail("failed call", "judge_pages", "round 1", "Timeout")
    added = lines()[len(first):]
    assert {e["session"] for e in added} == {2}
    assert added[1] == {**added[1], "kind": "failure", "failure": "failed call", "what": "Timeout"}


def test_a_pause_is_recorded_as_a_step_that_paused(tmp_path):
    import json

    from langgraph.errors import GraphInterrupt

    events = tmp_path / "events.jsonl"
    recorder = RunRecorder(Clock(), events=events)
    run = uuid4()
    recorder.on_chain_start({}, {}, run_id=run, metadata={"langgraph_node": "pause"}, name="pause")
    recorder.on_chain_error(GraphInterrupt(), run_id=run)

    last = json.loads(events.read_text(encoding="utf-8").splitlines()[-1])
    assert (last["step"], last["state"]) == ("pause", "paused") and "error" not in last
