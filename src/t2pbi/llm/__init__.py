"""LLM layer: builds the Azure OpenAI chat model. Prompts live with the code that uses them."""

from t2pbi.llm.breaker import LLMBreaker, LLMUnavailable, check_available
from t2pbi.llm.client import build_chat_model, message_text, provider_error_message
from t2pbi.llm.stand_in import NoAnswerChat

__all__ = [
    "LLMBreaker",
    "LLMUnavailable",
    "NoAnswerChat",
    "build_chat_model",
    "check_available",
    "message_text",
    "provider_error_message",
]
