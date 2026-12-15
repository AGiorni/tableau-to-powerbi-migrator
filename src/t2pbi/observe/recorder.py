"""A run's record: how long each graph step took, every model and tool call, and every LLM failure.

:class:`RunRecorder` is a LangChain callback handler, like the live log, passed in
``MigrationContext.callbacks``: it sees every step, model call and tool call of the run, from any
thread (the judge calls two at a time). It records:

- each graph step: its name, the phase it belongs to (the first pass, the first assessment, round
  k, the end), when it started and how long it took;
- each model call: its step, how long it took, its tokens by kind, or its error. A call's answer
  is matched to it by run id, so two calls in parallel aren't confused;
- each tool call: its step, the tool's name, how long it took, whether it failed;
- every LLM failure, never silently (the owner's call, 2026-12-09): calls that failed, attempts
  the OpenAI client retried inside a call (read from its own log, which no callback sees),
  answers a step couldn't use (t2pbi.llm.events), and the agent's tool calls whose arguments
  weren't valid JSON.

:meth:`RunRecorder.summary` adds it all up: time per phase and per kind of work, calls and tokens,
tool calls by name, the cost estimate when prices are set (t2pbi.config.Prices), and the LLM's
health.

Given a file (``events``), it also writes each record there as it happens, one JSON line each:
the run's live record, which the supervisor UI reads while the run goes (``t2pbi.ui.runs``). A
resumed run appends to the same file under the next session number, so its time and failures add
up across sessions. Kinds: ``session`` (``state`` start or end), ``step`` (``state`` start, end,
paused or error), ``call``, ``tool`` and ``failure``; every line has its wall-clock time (``at``)
and its session.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from t2pbi.config import Prices
from t2pbi.llm.client import provider_error_message
from t2pbi.observe.usage import Usage

# The steps of the first pass, and of the end of a run; the others belong to a round.
_FIRST_PASS = {"ingest", "unpack_extracts", "map_model", "translate_expressions", "validate_expressions",
               "map_visuals", "assemble", "validate_tmdl", "validate_pbir", "open_desktop"}
_END = {"close_desktop", "finalize_refine", "write_handover", "stop_without_llm"}
# What kind of work each step is, for the time breakdown.
_ACTIVITY = {
    "fix_round": "development agent (LLM)", "judge_pages": "visual judge (LLM)",
    "fix_layout": "layout agent (LLM, Desktop looks)", "pause": "paused, waiting for the user",
    "translate_expressions": "translator (LLM)", "map_visuals": "mapping, with the visual router (LLM)",
    "open_desktop": "Power BI Desktop", "sync_desktop": "Power BI Desktop",
    "assess": "measuring (Desktop: data, captures; validators)", "validate_tmdl": "validators",
    "validate_pbir": "validators",
}
_CLIENT_LOG = "openai._base_client"


@dataclass
class StepRecord:
    name: str
    phase: str
    started: float  # seconds since the run started
    seconds: float = 0.0


@dataclass
class CallRecord:
    step: str
    phase: str
    started: float
    seconds: float = 0.0
    usage: Usage = field(default_factory=Usage)
    error: str | None = None


@dataclass
class ToolRecord:
    step: str
    phase: str
    name: str
    seconds: float = 0.0
    error: str | None = None


@dataclass
class Failure:
    kind: str  # "failed call", "retried attempt", "unusable answer", "invalid tool call"
    step: str
    phase: str
    what: str
    at: float  # seconds since the run started


class RunRecorder(BaseCallbackHandler):
    """Records a run (module docstring). Use as a context manager, so the OpenAI client's log is
    listened to while the run lasts and let go after."""

    raise_error = False  # recording must never stop a migration

    def __init__(self, clock=time.monotonic, events: str | Path | None = None) -> None:
        self._clock = clock
        self._start = clock()
        self._lock = threading.Lock()
        self._events = Path(events) if events is not None else None
        self.session = _last_session(self._events) + 1 if self._events is not None else 0
        self._open_steps: dict[UUID, StepRecord] = {}
        self._open_calls: dict[UUID, CallRecord] = {}
        self._open_tools: dict[UUID, ToolRecord] = {}
        self._tool_args: dict[UUID, str] = {}
        self._last_cause = threading.local()
        self.steps: list[StepRecord] = []
        self.calls: list[CallRecord] = []
        self.tools: list[ToolRecord] = []
        self.failures: list[Failure] = []
        self._log_handler: logging.Handler | None = None
        self._log_level: int | None = None

    # ---------------------------------------------------------------- the client's own log

    def __enter__(self) -> Self:
        recorder = self

        class _Retries(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                recorder._client_log(record)

        logger = logging.getLogger(_CLIENT_LOG)
        self._log_handler, self._log_level = _Retries(level=logging.DEBUG), logger.level
        logger.addHandler(self._log_handler)
        logger.setLevel(logging.DEBUG)
        self._emit({"kind": "session", "state": "start"})
        return self

    def __exit__(self, *exc: object) -> None:
        logger = logging.getLogger(_CLIENT_LOG)
        if self._log_handler is not None:
            logger.removeHandler(self._log_handler)
            logger.setLevel(self._log_level or logging.NOTSET)
            self._log_handler = None
        self._emit({"kind": "session", "state": "end", "seconds": round(self._now(), 1)})

    def _client_log(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a log line we can't format isn't ours to break on
            return
        if message.startswith("Encountered"):
            self._last_cause.value = message.removeprefix("Encountered ").strip()
        elif message.startswith("Retrying request"):
            cause = getattr(self._last_cause, "value", None) or "no cause logged"
            step, phase = self._running()
            self._fail("retried attempt", step, phase, f"{message} after {cause}")

    # ---------------------------------------------------------------- graph steps

    def on_chain_start(self, serialized, inputs, *, run_id, metadata=None, name=None, **kwargs) -> None:
        metadata = metadata or {}
        if metadata.get("checkpoint_ns") or name != metadata.get("langgraph_node") or not name or name.startswith("__"):
            return  # a router, a chain inside a step, or LangGraph's own (__start__: its route to ingest or recover)
        step = StepRecord(name, _phase(name, inputs), self._now())
        with self._lock:
            self._open_steps[run_id] = step
        self._emit({"kind": "step", "state": "start", "step": step.name, "phase": step.phase})

    def on_chain_end(self, outputs, *, run_id, **kwargs) -> None:
        self._close_step(run_id, "end", None)

    def on_chain_error(self, error, *, run_id, **kwargs) -> None:
        if type(error).__name__ == "GraphInterrupt":  # the pause node waiting for the user
            self._close_step(run_id, "paused", None)
        else:
            self._close_step(run_id, "error", f"{type(error).__name__}: {error}"[:300])

    def _close_step(self, run_id: UUID, state: str, error: str | None) -> None:
        with self._lock:
            step = self._open_steps.pop(run_id, None)
            if step is not None:
                step.seconds = self._now() - step.started
                self.steps.append(step)
        if step is not None:
            self._emit({"kind": "step", "state": state, "step": step.name, "phase": step.phase,
                        "seconds": round(step.seconds, 2), **({"error": error} if error else {})})

    # ---------------------------------------------------------------- model calls

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs) -> None:
        step, phase = self._step_of(metadata)
        with self._lock:
            self._open_calls[run_id] = CallRecord(step, phase, self._now())

    def on_llm_start(self, serialized, prompts, *, run_id, metadata=None, **kwargs) -> None:
        self.on_chat_model_start(serialized, prompts, run_id=run_id, metadata=metadata)

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        usage, invalid = Usage(), []
        for generations in getattr(response, "generations", []):
            for generation in generations:
                message = getattr(generation, "message", None)
                usage += Usage.of(getattr(message, "usage_metadata", None))
                invalid += [c.get("name") or "tool" for c in getattr(message, "invalid_tool_calls", None) or []]
        with self._lock:
            call = self._open_calls.pop(run_id, None)
            if call is None:
                return
            call.seconds, call.usage = self._now() - call.started, usage
            self.calls.append(call)
        self._emit_call(call)
        for name in invalid:
            self._fail("invalid tool call", call.step, call.phase, f"a call of {name} whose arguments weren't valid JSON")

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        with self._lock:
            call = self._open_calls.pop(run_id, None)
            if call is None:
                return
            call.seconds, call.error = self._now() - call.started, provider_error_message(error)
            self.calls.append(call)
        self._emit_call(call)
        self._fail("failed call", call.step, call.phase, call.error)

    def _emit_call(self, call: CallRecord) -> None:
        self._emit({"kind": "call", "step": call.step, "phase": call.phase, "seconds": round(call.seconds, 2),
                    "usage": asdict(call.usage), **({"error": call.error} if call.error else {})})

    # ---------------------------------------------------------------- tool calls and events

    def on_tool_start(self, serialized, input_str, *, run_id, metadata=None, inputs=None, **kwargs) -> None:
        step, phase = self._step_of(metadata)
        with self._lock:
            tool = ToolRecord(step, phase, (serialized or {}).get("name") or "tool", seconds=self._now())
            self._open_tools[run_id] = tool
            self._tool_args[run_id] = _short(inputs if inputs else input_str)

    def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        self._close_tool(run_id, None)

    def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        self._close_tool(run_id, f"{type(error).__name__}: {error}"[:300])

    def _close_tool(self, run_id: UUID, error: str | None) -> None:
        with self._lock:
            tool = self._open_tools.pop(run_id, None)
            args = self._tool_args.pop(run_id, "")
            if tool is not None:
                tool.seconds, tool.error = self._now() - tool.seconds, error
                self.tools.append(tool)
        if tool is not None:
            self._emit({"kind": "tool", "step": tool.step, "phase": tool.phase, "tool": tool.name, "args": args,
                        "seconds": round(tool.seconds, 2), **({"error": error} if error else {})})

    def on_custom_event(self, name, data, *, run_id, metadata=None, **kwargs) -> None:
        from t2pbi.llm.events import UNUSABLE

        if name == UNUSABLE and isinstance(data, dict):
            step, phase = self._step_of(metadata)
            self._fail("unusable answer", step, phase, f"{data.get('where')}: {data.get('why')}")

    # ---------------------------------------------------------------- helpers

    def _now(self) -> float:
        return self._clock() - self._start

    def _fail(self, kind: str, step: str, phase: str, what: str) -> None:
        with self._lock:
            self.failures.append(Failure(kind, step, phase, what, self._now()))
        self._emit({"kind": "failure", "failure": kind, "step": step, "phase": phase, "what": what})

    def _emit(self, record: dict) -> None:
        """Append one record to the live event log, if there is one. Never raises: recording must
        never stop a migration."""

        if self._events is None:
            return
        line = json.dumps({"at": datetime.now(UTC).isoformat(timespec="milliseconds"), "session": self.session,
                           **record}, ensure_ascii=False)
        try:
            with self._lock:
                self._events.parent.mkdir(parents=True, exist_ok=True)
                with self._events.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
        except OSError:
            pass

    def _step_of(self, metadata: dict | None) -> tuple[str, str]:
        """The graph step a call belongs to (the first part of its checkpoint namespace), and that
        step's phase; else the step running now."""

        namespace = (metadata or {}).get("checkpoint_ns") or ""
        name = namespace.split(":", 1)[0] or (metadata or {}).get("langgraph_node")
        with self._lock:
            open_steps = list(self._open_steps.values())
        for step in reversed(open_steps):
            if step.name == name:
                return step.name, step.phase
        return self._running() if not name else (str(name), "?")

    def _running(self) -> tuple[str, str]:
        with self._lock:
            open_steps = list(self._open_steps.values())
        return (open_steps[-1].name, open_steps[-1].phase) if open_steps else ("?", "?")

    # ---------------------------------------------------------------- the sums

    def summary(self, prices: Prices | None = None) -> dict:
        """The run in numbers (module docstring), as plain data for JSON and for costs.md."""

        with self._lock:
            steps, calls, tools, failures = list(self.steps), list(self.calls), list(self.tools), list(self.failures)
        phases: dict[str, dict] = {}
        for step in steps:
            phase = phases.setdefault(step.phase, {"seconds": 0.0, "steps": {}})
            phase["seconds"] += step.seconds
            phase["steps"][step.name] = phase["steps"].get(step.name, 0.0) + step.seconds
        activity: Counter = Counter()
        for step in steps:
            activity[_ACTIVITY.get(step.name, "other steps")] += step.seconds
        by_step: dict[str, dict] = {}
        for call in calls:
            entry = by_step.setdefault(call.step, {"calls": 0, "failed": 0, "seconds": 0.0, "usage": Usage()})
            entry["calls"] += 1
            entry["failed"] += call.error is not None
            entry["seconds"] += call.seconds
            entry["usage"] += call.usage
        by_phase: dict[str, Usage] = {}
        for call in calls:
            by_phase[call.phase] = by_phase.get(call.phase, Usage()) + call.usage
        total = sum((c.usage for c in calls), Usage())
        tool_names: dict[str, dict] = {}
        for tool in tools:
            entry = tool_names.setdefault(tool.name, {"calls": 0, "failed": 0, "seconds": 0.0})
            entry["calls"] += 1
            entry["failed"] += tool.error is not None
            entry["seconds"] += tool.seconds
        kinds = Counter(f.kind for f in failures)
        return {
            "seconds": max((s.started + s.seconds for s in steps), default=0.0),
            "phases": phases,
            "activity": dict(activity.most_common()),
            "llm": {
                "calls": len(calls),
                "answered": sum(c.error is None for c in calls),
                "usage": asdict(total),
                "by_step": {name: {**e, "usage": asdict(e["usage"])} for name, e in by_step.items()},
                "by_phase": {name: asdict(u) for name, u in by_phase.items()},
                "cost": cost(total, prices),
                "cost_by_phase": {name: cost(u, prices) for name, u in by_phase.items()},
            },
            "tools": dict(sorted(tool_names.items(), key=lambda kv: -kv[1]["calls"])),
            "health": {
                "failed_calls": kinds["failed call"],
                "retried_attempts": kinds["retried attempt"],
                "unusable_answers": kinds["unusable answer"],
                "invalid_tool_calls": kinds["invalid tool call"],
                "clean": not failures,
                "failures": [asdict(f) for f in sorted(failures, key=lambda f: f.at)],
            },
        }


def cost(usage: Usage, prices: Prices | None) -> float | None:
    """The estimated cost in US dollars, or None when the prices aren't known. Cached input is
    billed at its own price (else as input); reasoning tokens are part of the output."""

    if prices is None or not prices.known:
        return None
    assert prices.input is not None and prices.output is not None
    cached_price = prices.cached_input if prices.cached_input is not None else prices.input
    fresh = usage.input - usage.cached
    return round((fresh * prices.input + usage.cached * cached_price + usage.output * prices.output) / 1_000_000, 4)


def _last_session(events: Path) -> int:
    """The highest session number already in an event log (0 when there is none)."""

    last = 0
    try:
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    last = max(last, int(json.loads(line).get("session") or 0))
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    return last


def _short(value: Any, limit: int = 160) -> str:
    """A tool call's arguments, short enough for a line in the activity feed."""

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _phase(name: str, inputs: Any) -> str:
    """The part of the run a step belongs to: the first pass, the first assessment (round 0),
    round k (plan_round starts the next one), or the end."""

    if name in _FIRST_PASS:
        return "first pass"
    if name in _END:
        return "end"
    get = inputs.get if isinstance(inputs, dict) else (lambda key: getattr(inputs, key, None))
    number = get("round") or 0
    if name == "plan_round":
        number += 1
    return f"round {number}" if number else "first assessment"
