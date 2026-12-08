"""The chat client: every model call has a time limit (DEVLOG 2026-12-08, a run held 3 hours)."""

from __future__ import annotations

import io
import re
import socket
import threading
import time

import pytest

from t2pbi.config import AzureOpenAIConfig
from t2pbi.llm import build_chat_model
from t2pbi.llm.breaker import unanswered
from t2pbi.llm.client import CONNECT_TIMEOUT, MAX_RETRIES
from t2pbi.observe import LiveLog


def _config(endpoint: str, **settings) -> AzureOpenAIConfig:
    # A key, so no Azure identity is asked for.
    return AzureOpenAIConfig(endpoint=endpoint, deployment="d", api_version="2024-08-01-preview", api_key="x",
                             **settings)


@pytest.mark.parametrize("responses_api", [False, True])
def test_every_call_has_a_time_limit_and_its_retries(responses_api):
    model = build_chat_model(_config("https://example.openai.azure.com/", timeout=42.0,
                                     use_responses_api=responses_api))
    timeout = model.root_client.timeout
    assert (timeout.read, timeout.write, timeout.pool, timeout.connect) == (42.0, 42.0, 42.0, CONNECT_TIMEOUT)
    assert model.root_client.max_retries == MAX_RETRIES == 2


class SilentServer:
    """Accepts connections and never answers: Azure's side of the run that waited 3 hours."""

    def __init__(self) -> None:
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen()
        self.port = self._socket.getsockname()[1]
        self.connections: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:  # closed
                return
            self.connections.append(connection)

    def close(self) -> None:
        self._socket.close()
        for connection in self.connections:
            connection.close()


@pytest.fixture
def silent_server(monkeypatch):
    # Straight to 127.0.0.1, never through a proxy the machine may have configured.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    server = SilentServer()
    yield server
    server.close()


def test_a_call_that_gets_no_answer_fails_within_its_limit(silent_server):
    from openai import APITimeoutError

    model = build_chat_model(_config(f"http://127.0.0.1:{silent_server.port}", timeout=0.3))
    out = io.StringIO()
    started = time.monotonic()
    with pytest.raises(APITimeoutError) as raised:
        model.invoke("Translate SUM([Sales])", config={"callbacks": [LiveLog(stream=out)]})
    elapsed = time.monotonic() - started
    assert unanswered(raised.value)  # what the LLM breaker counts (t2pbi.llm.breaker)

    # The first attempt and its retries, each given up after 0.3 s, with the client's backoff
    # (about 0.5 s, then 1 s) between them.
    assert len(silent_server.connections) == 1 + MAX_RETRIES
    assert 3 * 0.3 <= elapsed < 10
    # langchain-openai re-raises it as its own subclass (OpenAITimeoutError).
    [line] = out.getvalue().splitlines()
    assert re.fullmatch(r"    model call failed: \w*TimeoutError: Request timed out\.", line), line
