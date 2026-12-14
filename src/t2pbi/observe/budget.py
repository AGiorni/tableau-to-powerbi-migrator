"""A run's spending, and its budget: what every model call cost, as it happens, and whether the
run has spent what it was given (the owner's decisions, 2026-12-14).

:class:`BudgetMeter` is a LangChain callback handler, like the LLM breaker: every answered model
call of the run reaches it, with its usage by kind of token. It prices each call (``cost``, at the
run's prices: input, cached input and output, per 1M tokens; this deployment bills all uncached
input as cache writes, so "input" is the cache-write price), adds it up per graph step, and writes
the total to ``spend.json`` in the run's folder after each call, so a run that pauses, or a
process that ends, keeps it, and a UI can read it live.

The budget is checked between graph steps (the routers ask :attr:`BudgetMeter.exceeded`), never
inside an agent's conversation: a round in progress finishes, then the run pauses (the owner's
call). A run can therefore overshoot by up to one round and its assessment.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from t2pbi.config import Prices
from t2pbi.observe.recorder import cost
from t2pbi.observe.usage import Usage


@dataclass
class StepSpend:
    calls: int = 0
    usage: Usage = field(default_factory=Usage)
    cost: float = 0.0


class BudgetMeter(BaseCallbackHandler):
    """What the run has spent, per graph step, and its budget (None: no budget). ``path``: the
    run's ``spend.json``, written after every call; when it exists (a resumed run), its total and
    its budget, with what was added since, are the run's, and ``budget`` is ignored."""

    def __init__(self, prices: Prices, budget: float | None = None, path: Path | None = None,
                 currency: str = "USD") -> None:
        if not prices.known:
            raise ValueError("a budget needs the model's prices (T2PBI_PRICE_INPUT and T2PBI_PRICE_OUTPUT)")
        self.prices, self.budget, self.path, self.currency = prices, budget, path, currency
        self.steps: dict[str, StepSpend] = {}
        self.added: list[dict[str, Any]] = []  # each budget given: when, how much
        self._open: dict[UUID, str] = {}
        self._lock = threading.Lock()
        if path is not None and path.is_file():
            self._load(path)
        elif budget is not None:
            self.added.append({"at": _now(), "amount": budget})

    # ---------------------------------------------------------------- what it says

    @property
    def spent(self) -> float:
        return round(sum(s.cost for s in self.steps.values()), 4)

    @property
    def usage(self) -> Usage:
        total = Usage()
        for step in self.steps.values():
            total += step.usage
        return total

    @property
    def exceeded(self) -> bool:
        """Whether the run has spent its budget (never, without one)."""

        return self.budget is not None and self.spent >= self.budget

    def add(self, amount: float) -> None:
        """Give the run more to spend."""

        with self._lock:
            self.budget = (self.budget or 0.0) + amount
            self.added.append({"at": _now(), "amount": amount})
            self._save()

    def report(self) -> dict[str, Any]:
        """The spending so far, as plain data: the total, the budget, per step and per kind."""

        with self._lock:
            return self._snapshot()

    def describe(self) -> str:
        """The spending so far, as lines for a terminal or a report."""

        data = self.report()
        c = self.currency
        budget = f"{data['budget']:.2f} {c}" if data["budget"] is not None else "none"
        lines = [(f"Spent {data['spent']:.2f} {c} of a budget of {budget}; {data['calls']} model call(s), "
                  f"{Usage(**data['usage'])}.")]
        for name, step in sorted(data["steps"].items(), key=lambda kv: -kv[1]["cost"]):
            lines.append(f"  {name:22} {step['cost']:8.2f} {c}  {step['calls']:4} call(s)  {Usage(**step['usage'])}")
        return "\n".join(lines)

    # ---------------------------------------------------------------- callbacks

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs) -> None:
        with self._lock:
            self._open[run_id] = _step_of(metadata)

    def on_llm_start(self, serialized, prompts, *, run_id, metadata=None, **kwargs) -> None:
        self.on_chat_model_start(serialized, prompts, run_id=run_id, metadata=metadata)

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        usage = Usage()
        for generations in getattr(response, "generations", []):
            for generation in generations:
                usage += Usage.of(getattr(getattr(generation, "message", None), "usage_metadata", None))
        with self._lock:
            name = self._open.pop(run_id, "?")
            step = self.steps.setdefault(name, StepSpend())
            step.calls += 1
            step.usage += usage
            step.cost = round(step.cost + (cost(usage, self.prices) or 0.0), 6)
            self._save()

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        with self._lock:
            self._open.pop(run_id, None)  # no answer, nothing billed

    # ---------------------------------------------------------------- the file

    def _snapshot(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "budget": self.budget,
            "spent": round(sum(s.cost for s in self.steps.values()), 4),
            "calls": sum(s.calls for s in self.steps.values()),
            "usage": asdict(sum((s.usage for s in self.steps.values()), Usage())),
            "prices": {"input": self.prices.input, "cached_input": self.prices.cached_input, "output": self.prices.output},
            "added": list(self.added),
            "steps": {name: {"calls": s.calls, "usage": asdict(s.usage), "cost": round(s.cost, 4)}
                      for name, s in self.steps.items()},
        }

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._snapshot(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def _load(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.budget = data.get("budget")  # the run's, with what was added since it started
        self.added = list(data.get("added") or [])
        for name, step in (data.get("steps") or {}).items():
            self.steps[name] = StepSpend(int(step["calls"]), Usage(**step["usage"]), float(step["cost"]))


def _step_of(metadata: dict | None) -> str:
    """The graph step a call belongs to: the first part of its checkpoint namespace."""

    namespace = (metadata or {}).get("checkpoint_ns") or ""
    return namespace.split(":", 1)[0] or str((metadata or {}).get("langgraph_node") or "?")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
