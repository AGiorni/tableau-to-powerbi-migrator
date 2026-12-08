"""The LLM breaker: an LLM that stops answering stops the run (DEVLOG 2026-12-08)."""

from __future__ import annotations

import logging

import pytest
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelInvalidRequestError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from t2pbi.llm import LLMBreaker, LLMUnavailable, check_available
from t2pbi.llm.breaker import unanswered


@pytest.mark.parametrize("error", [
    ModelTimeoutError("Request timed out."),
    ModelConnectionError("Connection error."),
    ModelAuthenticationError("401"),
    ModelPermissionDeniedError("403"),
    ModelNotFoundError("404: the deployment doesn't exist"),
    ModelRateLimitError("429"),
    ModelAPIError("503"),
    LLMUnavailable("tripped"),
])
def test_no_answer_from_the_service(error):
    assert unanswered(error)


def test_a_failed_azure_sign_in_is_no_answer():
    from azure.core.exceptions import ClientAuthenticationError

    assert unanswered(ClientAuthenticationError("DefaultAzureCredential failed to retrieve a token"))


@pytest.mark.parametrize("error", [
    ModelInvalidRequestError("400: content filter"),
    ContextOverflowError("too long"),
    ValueError("an answer we couldn't read"),
])
def test_an_answer_that_is_an_error_is_an_answer(error):
    assert not unanswered(error)


class Outcomes(BaseChatModel):
    """Answers or fails call by call, from ``outcomes`` (a string answers, an exception is raised);
    ``hits`` counts the calls that reached it."""

    outcomes: list = Field(default_factory=list)
    hits: int = 0

    @property
    def _llm_type(self) -> str:
        return "outcomes"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        outcome = self.outcomes[self.hits]
        self.hits += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=outcome))])


def _call(model: BaseChatModel, breaker: LLMBreaker) -> BaseException | None:
    try:
        model.invoke("hi", config={"callbacks": [breaker]})
    except Exception as exc:  # noqa: BLE001 - what the caller would see
        return exc
    return None


def test_two_calls_in_a_row_with_no_answer_trip_it_and_the_next_call_never_reaches_the_model(caplog):
    model, breaker = Outcomes(outcomes=[ModelTimeoutError("Request timed out."), ModelConnectionError("refused")]), LLMBreaker()
    _call(model, breaker)
    assert breaker.reason is None  # one isn't enough
    _call(model, breaker)
    assert breaker.reason == "2 model call(s) in a row got no answer (the last: ModelConnectionError: refused)"

    with caplog.at_level(logging.WARNING):
        error = _call(model, breaker)
    assert isinstance(error, LLMUnavailable) and str(error) == breaker.reason
    assert model.hits == 2  # stopped before the model: no more waiting
    assert not [r for r in caplog.records if "LLMBreaker" in r.getMessage()]  # the run's stop says it once


@pytest.mark.parametrize("between", ["an answer", ModelInvalidRequestError("400: content filter")])
def test_an_answer_in_between_starts_the_count_again(between):
    timeout = ModelTimeoutError("Request timed out.")
    model, breaker = Outcomes(outcomes=[timeout, between, timeout, "an answer"]), LLMBreaker()
    for _ in range(4):
        _call(model, breaker)
    assert breaker.reason is None and model.hits == 4


def test_the_check_before_a_run():
    assert check_available(Outcomes(outcomes=["OK"])) is None
    assert check_available(Outcomes(outcomes=[""])) is None  # availability only: any answer will do
    assert check_available(Outcomes(outcomes=[ModelNotFoundError("DeploymentNotFound")])) == (
        "ModelNotFoundError: DeploymentNotFound")
