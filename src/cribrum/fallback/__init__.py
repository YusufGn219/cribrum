"""LLM yedeği: deterministik adaptörlerin çeviremediği karantina kayıtlarına başlık seçtirir."""

from __future__ import annotations

from cribrum.fallback.prompt import Prepared, Unreadable, prepare
from cribrum.fallback.run import (
    SOURCE_TYPE,
    FallbackOutcome,
    FallbackStoppedError,
    build_signal,
    process_record,
    run_fallback,
)

__all__ = [
    "SOURCE_TYPE",
    "FallbackOutcome",
    "FallbackStoppedError",
    "Prepared",
    "Unreadable",
    "build_signal",
    "prepare",
    "process_record",
    "run_fallback",
]
