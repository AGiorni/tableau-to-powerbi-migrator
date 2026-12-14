"""A live log of a migration in the terminal: each graph step, and inside the refinement agent
each model call and tool call, as they happen.

It's a LangChain callback handler: ``migrate()`` passes it to the graph in ``config["callbacks"]``
(from ``MigrationContext.callbacks``), and LangGraph hands it every event from every node,
including the model and tool calls inside them. Events are told apart by their metadata: a graph
step is a chain whose name is its own ``langgraph_node`` with no checkpoint namespace; a call made
inside a step carries that step's name as the first part of its ``checkpoint_ns``.

It only prints; it never changes what the graph does, and a printing error never stops a run.
Output goes to stderr, so the CLI's own results on stdout stay clean; plain ASCII, because the
Windows console's default code page can't print arrows or ticks.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any, TextIO
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from t2pbi.llm.client import provider_error_message
from t2pbi.observe.usage import Usage

# Report issues from these stages are printed as they're produced (the refinement's decisions).
_LIVE_STAGES = {"refine", "handover", "pause", "recover"}
_WIDTH = 160


class LiveLog(BaseCallbackHandler):
    """Prints a migration's progress. ``max_round_steps`` shows the agent's budget per round ("call 3/60")."""

    raise_error = False  # a printing problem must never stop a migration

    def __init__(self, stream: TextIO | None = None, max_round_steps: int | None = None) -> None:
        self.stream = stream or sys.stderr
        self.max_round_steps = max_round_steps
        self._lock = threading.Lock()  # one line printed at a time
        # The counts: a step may make its model calls in parallel (the judge: refine.judge).
        self._count_lock = threading.Lock()
        self._steps: dict[UUID, tuple[str, float]] = {}  # run id of a graph step -> (name, start)
        self._calls: dict[str, int] = {}  # graph step -> model calls made in it
        self._usage: dict[str, Usage] = {}  # graph step -> tokens its model calls used
        self._tools: dict[UUID, str] = {}

    # ---------------------------------------------------------------- graph steps

    def on_chain_start(self, serialized, inputs, *, run_id, metadata=None, name=None, **kwargs) -> None:
        metadata = metadata or {}
        if metadata.get("checkpoint_ns") or name != metadata.get("langgraph_node") or not name or name.startswith("__"):
            return  # a router, a chain inside a step, or LangGraph's own (__start__: its route to ingest or recover)
        self._steps[run_id] = (name, time.monotonic())
        self._calls[name], self._usage[name] = 0, Usage()
        self._print(f"> {name}{_step_label(name, inputs)}")

    def on_chain_end(self, outputs, *, run_id, **kwargs) -> None:
        step = self._steps.pop(run_id, None)
        if step is None:
            return
        name, started = step
        for issue in (outputs.get("issues") or []) if isinstance(outputs, dict) else []:
            if getattr(issue, "stage", None) in _LIVE_STAGES or getattr(issue, "severity", None) == "error":
                self._print(f"  * {issue.object_name}: {issue.message}")
        calls = self._calls.get(name, 0)
        extra = f", {calls} model call(s), {self._usage.get(name, Usage())}" if calls else ""
        self._print(f"  done {name} ({time.monotonic() - started:.1f}s{extra})")

    def on_chain_error(self, error, *, run_id, **kwargs) -> None:
        step = self._steps.pop(run_id, None)
        if step is None:
            return
        if type(error).__name__ == "GraphInterrupt":  # LangGraph's way of pausing (nodes.pause), not a failure
            value = getattr((getattr(error, "args", None) or [[None]])[0][0], "value", None)
            detail = value.get("detail") if isinstance(value, dict) else ""
            self._print(f"  PAUSED {step[0]}: {detail}".rstrip())
            summary = value.get("summary") if isinstance(value, dict) else None
            for line in (summary or "").splitlines():
                self._print(f"    {line}")
            return
        self._print(f"  FAILED {step[0]}: {type(error).__name__}: {error}")

    # ---------------------------------------------------------------- model and tool calls

    def on_chat_model_start(self, serialized, messages, *, metadata=None, **kwargs) -> None:
        step = _step_of(metadata)
        with self._count_lock:
            self._calls[step] = calls = self._calls.get(step, 0) + 1
        if step == "fix_round":
            budget = f"/{self.max_round_steps}" if self.max_round_steps else ""
            self._print(f"    model call {calls}{budget}")
        elif step == "fix_layout":  # its pages' calls together: each page has its own budget
            self._print(f"    model call {calls}")

    def on_llm_end(self, response, **kwargs) -> None:
        usage = Usage()
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                usage += Usage.of(getattr(message, "usage_metadata", None))
                for call in getattr(message, "invalid_tool_calls", None) or []:
                    # Not run, so no tool event follows: the agent is told where its JSON breaks.
                    raw = call.get("args")
                    size = f", {len(raw):,} chars" if isinstance(raw, str) else ""
                    self._print(f"      -> {call.get('name') or 'tool'}(<arguments that aren't valid JSON{size}>)")
        # This event carries no metadata; graph steps run one at a time, so it's the running one's.
        running = [name for name, _ in self._steps.values()]
        step = running[-1] if running else "?"
        with self._count_lock:
            self._usage[step] = self._usage.get(step, Usage()) + usage

    def on_llm_error(self, error, **kwargs) -> None:
        # After the OpenAI client's own retries, which no event shows: a call that got no answer
        # within its time limit, every attempt (t2pbi.llm.client), ends here.
        self._print(f"    model call failed: {provider_error_message(error)}")

    def on_custom_event(self, name, data, *, run_id, **kwargs) -> None:
        from t2pbi.llm.events import PROGRESS, UNUSABLE

        if name == UNUSABLE and isinstance(data, dict):  # never silent: the owner's call, 2026-12-09
            self._print(f"  ! LLM: {data.get('where')}: {data.get('why')}")
        elif name == PROGRESS and isinstance(data, dict):
            self._print(f"  . {data.get('what')}")

    def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs) -> None:
        name = (serialized or {}).get("name") or "tool"
        self._tools[run_id] = name
        self._print(f"      -> {name}({_args(inputs, input_str)})")

    def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        name = self._tools.pop(run_id, "tool")
        text = str(getattr(output, "content", output))
        if name in ("read_page", "read_visual"):
            self._print(f"      <- {name}: {len(text):,} characters")
            return
        lines = [line for line in text.splitlines() if line.strip()]
        first = lines[0] if lines else "(empty)"
        more = f" (+{len(lines) - 1} line(s))" if len(lines) > 1 else ""
        self._print(f"      <- {name}: {first}{more}")

    def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        self._print(f"      FAILED {self._tools.pop(run_id, 'tool')}: {type(error).__name__}: {error}")

    # ---------------------------------------------------------------- output

    def _print(self, line: str) -> None:
        if len(line) > _WIDTH:
            line = line[: _WIDTH - 3] + "..."
        encoding = getattr(self.stream, "encoding", None) or "utf-8"
        line = line.encode(encoding, errors="replace").decode(encoding)  # e.g. "…" on cp1252
        with self._lock:
            print(line, file=self.stream, flush=True)


def _step_of(metadata: dict | None) -> str:
    metadata = metadata or {}
    namespace = metadata.get("checkpoint_ns") or ""
    return namespace.split(":", 1)[0] if namespace else str(metadata.get("langgraph_node") or "?")


def _step_label(name: str, inputs: Any) -> str:
    """For the agent's round, which round and how many problems it has."""

    if name != "fix_round":
        return ""
    get = inputs.get if isinstance(inputs, dict) else lambda key: getattr(inputs, key, None)
    targets = get("round_targets") or []
    return f": round {get('round')} ({len(targets)} problem(s))"


def _args(inputs: dict | None, input_str: str) -> str:
    """A tool call's arguments, short: long values (a whole visual.json) shown by size."""

    if not isinstance(inputs, dict):
        return input_str[:80]
    parts = []
    for key, value in inputs.items():
        if isinstance(value, str):
            text = value
        elif isinstance(value, (dict, list)):  # a whole file, sent as a JSON object
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = repr(value)
        parts.append(f"{key}=<{len(text):,} chars>" if len(text) > 60 else f"{key}={value!r}")  # None, not 'None'
    return ", ".join(parts)
