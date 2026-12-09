"""Construct an Azure OpenAI chat model.

Prefers Entra ID (passwordless) auth via ``DefaultAzureCredential``; falls back to an API key
only when ``T2PBI_AZURE_OPENAI_API_KEY`` is set. Returns ``None`` when Azure OpenAI is not
configured; the CLI then stops, since a migration needs the LLM.

**Every call has a time limit.** ``AzureChatOpenAI`` defaults to ``timeout=None``, which the
OpenAI client takes as "wait forever": one request Azure never answered held a run for over 3
hours (DEVLOG 2026-12-08). Each attempt now waits at most ``AzureOpenAIConfig.timeout`` for its
answer (the read limit; our calls don't stream, so no byte arrives before the whole answer), and
the client retries a timed-out attempt ``MAX_RETRIES`` times. A call that still gets no answer
raises like any provider error, and its step degrades as it does for those.
"""

from __future__ import annotations

from typing import Any

from t2pbi.config import AzureOpenAIConfig, load_azure_openai_config

# Retries of a failed attempt (a timeout, a dropped connection, a 429 or a 5xx), by the OpenAI
# client itself: its default, set here so the worst case is visible. Worst case per call:
# (1 + MAX_RETRIES) x the timeout, plus a few seconds of backoff.
MAX_RETRIES = 2
# Seconds to open the connection: an unreachable endpoint fails fast, not after the answer limit.
CONNECT_TIMEOUT = 10.0


def provider_error_message(exc: Exception, limit: int = 300) -> str:
    """A one-line, bounded description of a failed model call, for the migration report."""

    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def message_text(message: Any) -> str:
    """The text of a model's answer. Chat Completions returns a string; the Responses API returns
    a list of content blocks (text, reasoning, tool calls), whose text blocks are joined."""

    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block if isinstance(block, str) else str(block.get("text", ""))
            for block in content
            if isinstance(block, str) or (isinstance(block, dict) and block.get("type") == "text")
        )
    return ""


def build_chat_model(config: AzureOpenAIConfig | None = None) -> Any | None:
    """Return a configured ``AzureChatOpenAI`` instance, or ``None`` if unavailable."""

    config = config or load_azure_openai_config()
    if not config.is_configured:
        return None

    # Imported here, not at module level, so the deterministic path never pays to load them.
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider
    from langchain_openai import AzureChatOpenAI
    from openai import Timeout

    common: dict[str, Any] = {
        "azure_endpoint": config.endpoint,
        "azure_deployment": config.deployment,
        "api_version": config.api_version,
        "timeout": Timeout(config.timeout, connect=min(CONNECT_TIMEOUT, config.timeout)),
        "max_retries": MAX_RETRIES,
    }
    if config.temperature is not None:  # reasoning models accept only their default
        common["temperature"] = config.temperature
    if config.use_responses_api:
        common["use_responses_api"] = True
    if config.reasoning_effort is not None:  # else the model's own default
        common["reasoning_effort"] = config.reasoning_effort

    if config.api_key:
        return AzureChatOpenAI(api_key=config.api_key, **common)

    token_provider = get_bearer_token_provider(
        DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
    )
    return AzureChatOpenAI(azure_ad_token_provider=token_provider, **common)
