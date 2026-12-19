"""Real tiktoken token accounting and dual-layer context window budget evaluation."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

import tiktoken
from pydantic import BaseModel, ConfigDict, Field

from datapilot.core.errors import RecoverableToolError

DEFAULT_ENCODING = "cl100k_base"
DEFAULT_FOLD_THRESHOLD_RATIO = 0.60
DEFAULT_SINGLE_TOOL_CHAR_LIMIT = 8_000
_TOKENS_PER_MESSAGE = 3
_TOKENS_PER_NAME = 1
_REPLY_PRIMING_TOKENS = 3


@lru_cache(maxsize=32)
def _resolve_encoding(model: str | None, fallback_encoding: str) -> tiktoken.Encoding:
    if model:
        try:
            return tiktoken.encoding_for_model(model)
        except KeyError:
            pass
    return tiktoken.get_encoding(fallback_encoding)


class TokenCounter:
    """Accurate token counter backed by cached tiktoken BPE encodings."""

    def __init__(self, default_encoding: str = DEFAULT_ENCODING) -> None:
        self._default_encoding = default_encoding

    def _encoding_for(self, model: str | None) -> tiktoken.Encoding:
        normalized = model.strip() if model else None
        return _resolve_encoding(normalized or None, self._default_encoding)

    def count_text(self, text: str, model: str | None = None) -> int:
        """Count tokens in plain text using tiktoken ordinary BPE encoding."""
        if not text:
            return 0
        encoding = self._encoding_for(model)
        return len(encoding.encode_ordinary(text))

    def count_messages(
        self,
        messages: Sequence[Mapping[str, Any]],
        model: str | None = None,
    ) -> int:
        """Count chat message tokens including per-message framing and reply priming overhead."""
        if not messages:
            return 0
        encoding = self._encoding_for(model)
        total = _REPLY_PRIMING_TOKENS
        for message in messages:
            total += _TOKENS_PER_MESSAGE
            for key, value in message.items():
                if value is None:
                    continue
                if isinstance(value, str):
                    total += len(encoding.encode_ordinary(value))
                else:
                    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                    total += len(encoding.encode_ordinary(serialized))
                if key == "name" and value:
                    total += _TOKENS_PER_NAME
        return total


class ContextBudgetStatus(BaseModel):
    """Snapshot of context token utilization keeping protected semantic buckets intact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    protected_tokens: int = Field(ge=0)
    history_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    max_context_tokens: int = Field(gt=0)
    utilization_ratio: float = Field(ge=0.0)
    fold_threshold_ratio: float = Field(gt=0.0, le=1.0)
    should_fold: bool
    available_history_tokens: int = Field(ge=0)
    single_tool_char_limit: int = Field(gt=0)


def check_context_budget(
    protected_tokens: int,
    history_tokens: int,
    max_context_tokens: int,
    *,
    fold_threshold_ratio: float = DEFAULT_FOLD_THRESHOLD_RATIO,
    single_tool_char_limit: int = DEFAULT_SINGLE_TOOL_CHAR_LIMIT,
) -> ContextBudgetStatus:
    """Evaluate context token budget without trimming protected semantic tokens.

    Keeps the token-based context window strictly separate from the character-based
    ``single_tool_char_limit`` (default 8,000 chars). ``available_history_tokens`` reports
    remaining token headroom for history before hitting ``max_context_tokens``.
    """
    if protected_tokens < 0 or history_tokens < 0:
        raise ValueError("Token counts must be non-negative.")
    if max_context_tokens <= 0:
        raise ValueError("max_context_tokens must be positive.")
    if not (0.0 < fold_threshold_ratio <= 1.0):
        raise ValueError("fold_threshold_ratio must be in (0.0, 1.0].")
    if single_tool_char_limit <= 0:
        raise ValueError("single_tool_char_limit must be positive.")
    if protected_tokens >= max_context_tokens:
        raise RecoverableToolError(
            "PROTECTED_CONTEXT_EXCEEDS_WINDOW",
            (
                f"Protected semantic tokens ({protected_tokens}) meet or exceed "
                f"max_context_tokens ({max_context_tokens}); protected bucket cannot be trimmed."
            ),
            details={
                "protected_tokens": protected_tokens,
                "max_context_tokens": max_context_tokens,
            },
        )
    total_tokens = protected_tokens + history_tokens
    utilization_ratio = total_tokens / max_context_tokens
    return ContextBudgetStatus(
        protected_tokens=protected_tokens,
        history_tokens=history_tokens,
        total_tokens=total_tokens,
        max_context_tokens=max_context_tokens,
        utilization_ratio=utilization_ratio,
        fold_threshold_ratio=fold_threshold_ratio,
        should_fold=utilization_ratio >= fold_threshold_ratio,
        available_history_tokens=max(0, max_context_tokens - total_tokens),
        single_tool_char_limit=single_tool_char_limit,
    )
