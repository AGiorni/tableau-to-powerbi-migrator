"""What model calls cost, by kind of token: input (of which cached) and output (of which reasoning).

The provider reports the kinds with every answer (LangChain's ``usage_metadata``). They are priced
differently: Azure caches a prompt's repeated start and bills cached input at a discount, and a
reasoning model's reasoning is billed as output. A total alone can't say what a run cost.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook


@dataclass(frozen=True)
class Usage:
    input: int = 0
    cached: int = 0  # of the input, read from the provider's prompt cache
    output: int = 0
    reasoning: int = 0  # of the output

    @classmethod
    def of(cls, metadata: Mapping[str, Any] | None) -> Usage:
        """From one answer's ``usage_metadata``; empty without one. Cached and reasoning tokens may
        carry a service-tier prefix ("priority_cache_read"), so every key ending in them counts."""

        metadata = metadata or {}
        details_in = metadata.get("input_token_details") or {}
        details_out = metadata.get("output_token_details") or {}
        return cls(
            input=int(metadata.get("input_tokens") or 0),
            cached=sum(int(v or 0) for k, v in details_in.items() if k.endswith("cache_read")),
            output=int(metadata.get("output_tokens") or 0),
            reasoning=sum(int(v or 0) for k, v in details_out.items() if k.endswith("reasoning")),
        )

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.input + other.input, self.cached + other.cached,
                     self.output + other.output, self.reasoning + other.reasoning)

    @property
    def total(self) -> int:
        return self.input + self.output

    def __str__(self) -> str:
        return (f"{self.total:,} tokens: in {self.input:,} (cached {self.cached:,}), "
                f"out {self.output:,} (reasoning {self.reasoning:,})")


class UsageCounter(BaseCallbackHandler):
    """Counts the model calls answered, and their tokens, while :func:`counting_usage` is open."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0
        self.usage = Usage()

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        usage = Usage()
        for generations in response.generations:
            for generation in generations:
                usage += Usage.of(getattr(getattr(generation, "message", None), "usage_metadata", None))
        with self._lock:
            self.calls += 1
            self.usage += usage


# LangChain adds the counter held here to every run started while it is set, the way its own
# get_usage_metadata_callback does: passing a callback in a run's config would replace the ones
# the run inherits (the live log, the traces) instead of joining them.
_COUNTER: ContextVar[UsageCounter | None] = ContextVar("t2pbi_usage_counter", default=None)
register_configure_hook(_COUNTER, inheritable=True)


@contextmanager
def counting_usage() -> Iterator[UsageCounter]:
    """Count the model calls made inside the block, whatever ends it."""

    counter = UsageCounter()
    token = _COUNTER.set(counter)
    try:
        yield counter
    finally:
        _COUNTER.reset(token)
