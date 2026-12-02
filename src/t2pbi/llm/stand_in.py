"""A chat model that never answers: for tests and offline scoring, never for a migration.

t2pbi needs an LLM: the CLI won't run without Azure OpenAI, and ``MigrationContext.chat_model`` is
required. Tests, CI and the scoring scripts still need runs that are offline and identical every
time, so they pass this stand-in. It answers every call with nothing, as a model that can't help
would, so each LLM step takes its failure path, the one a real run takes when an answer is
unusable: a calculation stays ``BLANK()`` with an error, an unmatched sheet is skipped with a
warning, the agent changes nothing.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class NoAnswerChat(BaseChatModel):
    """Answers every call with an empty message."""

    @property
    def _llm_type(self) -> str:
        return "no-answer"

    def bind_tools(self, tools: Any, **kwargs: Any) -> NoAnswerChat:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])
