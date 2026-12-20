"""Minimal token-budget history truncation keeping tool call/reply pairs intact."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from datapilot.llm.tokens import TokenCounter


def _split_atomic_units(messages: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group assistant(tool_calls) with all immediately following tool reply messages."""
    units: list[list[dict[str, Any]]] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            group = [msg]
            next_idx = idx + 1
            while next_idx < total and messages[next_idx].get("role") == "tool":
                group.append(messages[next_idx])
                next_idx += 1
            units.append(group)
            idx = next_idx
        else:
            units.append([msg])
            idx += 1
    return units


def truncate_history_to_budget(
    protected_messages: Sequence[Mapping[str, Any]],
    history_messages: Sequence[Mapping[str, Any]],
    *,
    max_context_tokens: int,
    token_counter: TokenCounter | None = None,
    model: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Drop oldest atomic history units until total tokens fit max_context_tokens.

    Protected system/semantic messages are never touched. The last atomic unit and the
    most recent user message are always preserved even if the budget is extremely tight.
    Returns ``(kept_messages, dropped_message_count)``.
    """
    if max_context_tokens <= 0:
        raise ValueError("max_context_tokens must be positive.")
    copied = [copy.deepcopy(dict(msg)) for msg in history_messages]
    if not copied:
        return [], 0

    counter = token_counter if token_counter is not None else TokenCounter()
    protected_tokens = counter.count_messages(protected_messages, model=model)
    if protected_tokens + counter.count_messages(copied, model=model) <= max_context_tokens:
        return copied, 0

    units = _split_atomic_units(copied)
    if len(units) <= 1:
        return copied, 0

    last_user_unit_idx: int | None = None
    for idx, unit in enumerate(units):
        if len(unit) == 1 and unit[0].get("role") == "user":
            last_user_unit_idx = idx

    dropped_messages = 0
    while len(units) > 1:
        flat = [msg for unit in units for msg in unit]
        if protected_tokens + counter.count_messages(flat, model=model) <= max_context_tokens:
            break
        # Drop the oldest non-pinned unit (preserve the latest user message and final unit).
        drop_idx = 0
        if last_user_unit_idx == 0:
            if len(units) <= 2:
                break
            drop_idx = 1
        removed = units.pop(drop_idx)
        dropped_messages += len(removed)
        if last_user_unit_idx is not None and drop_idx < last_user_unit_idx:
            last_user_unit_idx -= 1

    kept = [msg for unit in units for msg in unit]
    return kept, dropped_messages


__all__ = ["truncate_history_to_budget"]
