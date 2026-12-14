"""An LLM that stops answering stops the run (the owner's decision, 2026-12-08; DEVLOG).

The LLM is required. An unusable *answer* degrades the step that asked (a calculation stays
``BLANK()``, a sheet falls back to the rules, a page goes unjudged), but **no answer at all** is
not an answer to degrade: every later step would wait out its own time limit (about 6 minutes a
call, ``t2pbi.llm.client``) and fail the same way, and the run would end hours later with a
degraded project and the cause buried in dozens of lines. So it is treated as an LLM that isn't
configured: the run stops, and the CLI exits 2.

- :class:`LLMBreaker` watches every model call of a run. It is a LangChain callback handler, so
  it sees the calls of every step (the translator, the visual router, the judge, the agent)
  without any of them changing. After ``UNANSWERED_IN_A_ROW`` calls in a row that got no
  answer, it **trips**: every later call fails at once with :class:`LLMUnavailable`, without
  reaching the model, and the graph's routers take the ``llm_lost`` route.
- "No answer" is LangChain's own classification of provider errors (``langchain_core.exceptions``,
  which langchain-openai raises): a timeout, no connection, the service refusing the
  credentials (401, 403), a deployment it can't find (404), or still a rate limit (429) or a
  server error (5xx) after the client's own retries; and a failed Entra ID sign-in. Anything
  else, an invalid request (400) included, means the service answered: that resets the count.
- :func:`check_available` is the CLI's check before a run starts: one tiny call.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelTimeoutError,
)

from t2pbi.llm.client import provider_error_message

# Model calls in a row with no answer before the LLM counts as unavailable (the owner's choice).
# Each call has already been tried 3 times by the client, so 2 calls are 6 failed attempts.
UNANSWERED_IN_A_ROW = 2

_NO_ANSWER: tuple[type[BaseException], ...] = (
    ModelTimeoutError,
    ModelConnectionError,
    ModelAuthenticationError,
    ModelPermissionDeniedError,
    ModelNotFoundError,
    ModelRateLimitError,
    ModelAPIError,
)


class LLMUnavailable(Exception):
    """The LLM stopped answering: raised for every model call after the breaker tripped."""


def unanswered(error: BaseException) -> bool:
    """Whether a failed model call got no answer from the service (as opposed to an answer that
    was an error, such as an invalid request)."""

    if isinstance(error, (*_NO_ANSWER, LLMUnavailable)):
        return True
    try:  # a failed Entra ID sign-in, raised by the token provider (azure-identity)
        from azure.core.exceptions import ClientAuthenticationError
    except ImportError:
        return False
    return isinstance(error, ClientAuthenticationError)


class LLMBreaker(BaseCallbackHandler):
    """Counts model calls in a row that got no answer; at ``threshold`` it trips, and every later
    call raises :class:`LLMUnavailable` before reaching the model. ``reason`` says why (None
    while the LLM is answering)."""

    raise_error = True  # what lets on_chat_model_start stop a call

    def __init__(self, threshold: int = UNANSWERED_IN_A_ROW) -> None:
        self.threshold = threshold
        self.reason: str | None = None
        self._unanswered = 0
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Let calls through again: a paused run resumes, the service back (``nodes.pause``)."""

        with self._lock:
            self.reason, self._unanswered = None, 0

    def on_chat_model_start(self, serialized: Any, messages: Any, **kwargs: Any) -> None:
        if self.reason is not None:
            raise LLMUnavailable(self.reason)

    def on_llm_start(self, serialized: Any, prompts: Any, **kwargs: Any) -> None:
        if self.reason is not None:
            raise LLMUnavailable(self.reason)

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        with self._lock:
            self._unanswered = 0

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        with self._lock:
            if not unanswered(error):
                self._unanswered = 0  # the service answered, with an error
                return
            self._unanswered += 1
            if self.reason is None and self._unanswered >= self.threshold:
                self.reason = (f"{self._unanswered} model call(s) in a row got no answer (the last: "
                               f"{provider_error_message(error)})")


class _QuietBreaker(logging.Filter):
    """LangChain logs a warning for every exception a callback raises, so each call the breaker
    stops would print one: the run's stop says it once instead."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (isinstance(record.args, tuple) and record.args[:1] == (LLMBreaker.__name__,))


logging.getLogger("langchain_core.callbacks.manager").addFilter(_QuietBreaker())


def check_available(chat_model: Any) -> str | None:
    """One tiny call: None if the LLM answers (whatever it says), else why it didn't."""

    from langchain_core.messages import HumanMessage

    try:
        chat_model.invoke([HumanMessage(content="Reply with the word OK.")])
    except Exception as exc:  # noqa: BLE001 - any failure means the run can't use this LLM
        return provider_error_message(exc)
    return None
