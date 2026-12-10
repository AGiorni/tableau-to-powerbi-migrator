"""An LLM answer a step couldn't use, made visible.

A call that gets no answer is seen by every callback (``on_llm_error``), and two in a row stop the
run (t2pbi.llm.breaker). An answer that came back but couldn't be used (no JSON, a rejected
choice, a calculation left ``BLANK()`` after its last attempt) degrades its step, and nothing saw
it but a line in the report, or nothing at all (the visual router). These runs test how well the
pipeline works, so every such answer must be seen (the owner's call, 2026-12-09): each step that
drops an answer says so with :func:`report_unusable`, a LangChain custom event every callback of
the run receives (the live log prints it, t2pbi.observe.recorder lists it).
"""

from __future__ import annotations

from langchain_core.callbacks.manager import dispatch_custom_event

# The custom events' names, as callbacks receive them (``on_custom_event``).
UNUSABLE = "t2pbi.llm_unusable"
# Where a long step is (the layout stage: which page), for the live log.
PROGRESS = "t2pbi.progress"


def report_unusable(where: str, why: str) -> None:
    """Tell the run's callbacks that an LLM answer in ``where`` couldn't be used, and why. Outside a
    run (a test calling a step directly) there is no one to tell: nothing happens."""

    _dispatch(UNUSABLE, {"where": where, "why": why})


def report_progress(what: str) -> None:
    """Tell the run's callbacks where a long step is ("page 'viz' (1 of 3)"), so a live log shows
    it moving. Outside a run, nothing happens."""

    _dispatch(PROGRESS, {"what": what})


def _dispatch(name: str, data: dict) -> None:
    try:
        dispatch_custom_event(name, data)
    except RuntimeError:  # no parent run: not inside the graph
        pass
