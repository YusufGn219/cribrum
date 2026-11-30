"""Yerel LLM sunucusuna (OpenAI uyumlu) erişim."""

from cribrum.llm.client import (
    Completion,
    LLMEmptyAnswerError,
    LLMError,
    LLMHTTPError,
    LLMInvalidResponseError,
    LLMReasoningLeakError,
    LLMRequestError,
    LLMTimeoutError,
    LLMTransportError,
    LLMTruncatedError,
    LLMUnreachableError,
    complete,
)

__all__ = [
    "Completion",
    "LLMEmptyAnswerError",
    "LLMError",
    "LLMHTTPError",
    "LLMInvalidResponseError",
    "LLMReasoningLeakError",
    "LLMRequestError",
    "LLMTimeoutError",
    "LLMTransportError",
    "LLMTruncatedError",
    "LLMUnreachableError",
    "complete",
]
