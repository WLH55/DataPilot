"""Context budget accounting, tool output truncation, and Level-1 ~60% pruning."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from datapilot.core.contracts import ChatMessage

EFFECTIVE_CONTEXT_CAP = 128_000
LEVEL1_PRUNE_RATIO = 0.60
MAX_TOOL_PREVIEW_ROWS = 40
MAX_TOOL_CELL_CHARS = 200
MAX_TOOL_OUTPUT_CHARS = 20_000
_MIN_FOLDABLE_TOOL_CHARS = 200

__all__ = [
    "EFFECTIVE_CONTEXT_CAP",
    "LEVEL1_PRUNE_RATIO",
    "MAX_TOOL_CELL_CHARS",
    "MAX_TOOL_OUTPUT_CHARS",
    "MAX_TOOL_PREVIEW_ROWS",
    "current_prompt_tokens",
    "effective_context_limit",
    "estimate_messages_tokens",
    "estimate_text_tokens",
    "prune_old_tool_outputs",
    "truncate_cell_value",
    "truncate_rows_preview",
    "truncate_tool_payload",
]


def effective_context_limit(model_window: int, *, hard_cap: int | None = None) -> int:
    """Respect explicit model_window (>=1024); apply optional hard_cap only when specified."""
    clamped = max(model_window, 1024)
    return min(clamped, hard_cap) if hard_cap is not None else clamped


def estimate_text_tokens(text: str) -> int:
    """Zero-dependency conservative token estimator (no tiktoken).

    Counts non-ASCII / CJK chars at 1.5 tokens and ASCII chars at 0.25 tokens (4 chars/token).
    """
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_cnt = len(text) - non_ascii
    return math.ceil(non_ascii * 1.5 + ascii_cnt * 0.25)


def estimate_message_tokens(message: ChatMessage) -> int:
    """Estimate tokens for one ChatMessage including tool call names and arguments."""
    total = 4  # fixed per-message framing overhead
    if message.content:
        total += estimate_text_tokens(message.content)
    if message.reasoning_content:
        total += estimate_text_tokens(message.reasoning_content)
    for tc in message.tool_calls:
        total += 6 + estimate_text_tokens(tc.name) + estimate_text_tokens(tc.arguments)
    return total


def estimate_messages_tokens(messages: Sequence[ChatMessage]) -> int:
    """Estimate total prompt tokens for a message list."""
    return sum(estimate_message_tokens(msg) for msg in messages)


def current_prompt_tokens(
    messages: Sequence[ChatMessage],
    *,
    last_measured_prompt_tokens: int | None,
    messages_at_last_measurement: int = 0,
) -> int:
    """Prefer latest real usage.prompt_tokens plus incremental delta; fallback to estimator."""
    if last_measured_prompt_tokens is not None and 0 < messages_at_last_measurement <= len(
        messages
    ):
        delta = estimate_messages_tokens(messages[messages_at_last_measurement:])
        return last_measured_prompt_tokens + delta
    return estimate_messages_tokens(messages)


def truncate_cell_value(value: Any, *, max_chars: int = MAX_TOOL_CELL_CHARS) -> Any:
    """Truncate oversized string cell values to at most max_chars characters."""
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value
        return value[: max(max_chars - 3, 1)] + "..."
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if len(text) <= max_chars:
        return text
    return text[: max(max_chars - 3, 1)] + "..."


def truncate_rows_preview(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int = MAX_TOOL_PREVIEW_ROWS,
    max_cell_chars: int = MAX_TOOL_CELL_CHARS,
) -> tuple[list[dict[str, Any]], bool]:
    """Keep at most max_rows rows and truncate every cell to <= max_cell_chars."""
    truncated = len(rows) > max_rows
    preview: list[dict[str, Any]] = []
    for row in rows[:max_rows]:
        preview.append(
            {str(k): truncate_cell_value(v, max_chars=max_cell_chars) for k, v in row.items()}
        )
    return preview, truncated


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def truncate_tool_payload(
    payload: Mapping[str, Any],
    *,
    max_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> str:
    """Serialize a tool payload into compact JSON strictly bounded by max_chars."""
    data: dict[str, Any] = dict(payload)
    encoded = _compact_json(data)
    if len(encoded) <= max_chars:
        return encoded

    # Progressively shrink bulky optional fields first while preserving core schema/rules.
    droppable_keys = frozenset({"verified_queries", "fallback_join_paths", "catalog"})
    shrink_order = (
        "verified_queries",
        "catalog",
        "fallback_join_paths",
        "preview_display_rows",
        "preview_rows",
        "rows",
        "display_rows",
        "joins",
        "value_anchors",
        "metrics",
        "tables",
    )
    for key in shrink_order:
        if len(encoded) <= max_chars:
            break
        val = data.get(key)
        if isinstance(val, list) and val:
            min_len = 0 if key in droppable_keys else 1
            while len(val) > min_len and len(encoded) > max_chars:
                val = val[: len(val) // 2]
                if not val and key in droppable_keys:
                    data.pop(key, None)
                else:
                    data[key] = val
                data["truncated"] = True
                encoded = _compact_json(data)
        elif key == "catalog" and isinstance(val, Mapping):
            data.pop(key, None)
            data["truncated"] = True
            encoded = _compact_json(data)

    if len(encoded) <= max_chars:
        return encoded

    # Final hard cap guaranteed to produce valid JSON strictly <= max_chars.
    prefix_budget = max(max_chars - 120, 16)
    while prefix_budget > 0:
        fallback = {
            "status": data.get("status", "ok"),
            "truncated": True,
            "summary": encoded[:prefix_budget] + "...",
        }
        final_str = _compact_json(fallback)
        if len(final_str) <= max_chars:
            return final_str
        overflow = len(final_str) - max_chars
        prefix_budget = max(0, prefix_budget - max(overflow, 32))
    return _compact_json({"status": data.get("status", "ok"), "truncated": True})


def prune_old_tool_outputs(
    messages: Sequence[ChatMessage],
    *,
    effective_limit: int,
    estimated_tokens: int,
    prune_ratio: float = LEVEL1_PRUNE_RATIO,
    protected_tool_call_ids: frozenset[str] = frozenset(),
    fold_summaries: Mapping[str, str] | None = None,
) -> tuple[list[ChatMessage], bool]:
    """Level-1 (~60%) zero-cost pruning folding old large tool outputs into 1-line pointers.

    Always protects:
    - system / user / assistant messages
    - the latest retrieve_context / expand_table output (active rules & schema)
    - the latest run_warehouse_sql output (latest DataObject summary)
    - any tool_call_id listed in protected_tool_call_ids
    - tool messages belonging to the most recent assistant tool-calling turn
    """
    threshold = int(effective_limit * prune_ratio)
    result = list(messages)
    if estimated_tokens < threshold:
        return result, False

    protected_indices: set[int] = set()

    # Protect the latest retrieve_context (rules/metrics), latest expand_table, and latest SQL.
    latest_retrieve_idx: int | None = None
    latest_expand_idx: int | None = None
    latest_sql_idx: int | None = None
    for idx, msg in enumerate(result):
        if msg.role != "tool":
            continue
        if msg.tool_call_id and msg.tool_call_id in protected_tool_call_ids:
            protected_indices.add(idx)
        if msg.name == "retrieve_context":
            latest_retrieve_idx = idx
        elif msg.name == "expand_table":
            latest_expand_idx = idx
        elif msg.name == "run_warehouse_sql":
            latest_sql_idx = idx
    if latest_retrieve_idx is not None:
        protected_indices.add(latest_retrieve_idx)
    if latest_expand_idx is not None:
        protected_indices.add(latest_expand_idx)
    if latest_sql_idx is not None:
        protected_indices.add(latest_sql_idx)

    # Protect tool receipts belonging to the most recent assistant turn with tool_calls.
    last_tc_assistant_idx: int | None = None
    for idx in range(len(result) - 1, -1, -1):
        if result[idx].role == "assistant" and result[idx].tool_calls:
            last_tc_assistant_idx = idx
            break
    if last_tc_assistant_idx is not None:
        for idx in range(last_tc_assistant_idx + 1, len(result)):
            if result[idx].role == "tool":
                protected_indices.add(idx)
            else:
                break

    summaries = fold_summaries or {}
    current_tokens = estimated_tokens
    pruned = False

    for idx, msg in enumerate(result):
        if current_tokens < threshold:
            break
        if msg.role != "tool" or idx in protected_indices:
            continue
        content = msg.content or ""
        if len(content) <= _MIN_FOLDABLE_TOOL_CHARS or content.startswith("[已折叠:"):
            continue
        pointer = (
            summaries.get(msg.tool_call_id or "")
            or f"[已折叠: 历史工具 {msg.name or 'tool'} 输出（原 {len(content)} 字符）]"
        )
        old_tokens = estimate_text_tokens(content)
        new_tokens = estimate_text_tokens(pointer)
        if new_tokens >= old_tokens:
            continue
        result[idx] = ChatMessage(
            role="tool",
            content=pointer,
            tool_call_id=msg.tool_call_id,
            name=msg.name,
        )
        current_tokens = max(0, current_tokens - (old_tokens - new_tokens))
        pruned = True

    return result, pruned
