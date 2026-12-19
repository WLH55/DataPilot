"""Crash-safe reconciliation for dangling assistant tool_calls in resumed checkpoints."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from typing import Any

INTERRUPTED_TOOL_CODE = "TOOL_CALL_INTERRUPTED"
INTERRUPTED_TOOL_MESSAGE = "Prior execution interrupted before tool completed."
INTERRUPTED_TOOL_CONTENT = json.dumps(
    {
        "status": "interrupted",
        "code": INTERRUPTED_TOOL_CODE,
        "message": INTERRUPTED_TOOL_MESSAGE,
    },
    ensure_ascii=False,
)


def _extract_tool_calls(message: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Extract ordered (call_id, func_name) pairs from an assistant message's tool_calls."""
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        return []
    extracted: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        call_id = str(raw_id).strip() if raw_id is not None else ""
        if not call_id or call_id in seen_ids:
            continue
        seen_ids.add(call_id)
        fn = item.get("function")
        raw_name = fn.get("name") if isinstance(fn, Mapping) else item.get("name")
        func_name = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() else ""
        extracted.append((call_id, func_name or "unknown"))
    return extracted


def reconcile_dangling_tool_calls(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return a deep-copied history with synthetic interrupted replies for orphaned tool calls.

    For every ``assistant`` message declaring ``tool_calls``, any ``id`` lacking a matching
    ``tool`` message in the immediately following contiguous tool-reply block receives a
    deterministic synthetic ``status="interrupted"`` tool response directly after existing
    tool replies for that assistant turn. Clean histories are returned unchanged as copies.
    """
    reconciled: list[dict[str, Any]] = []
    total = len(messages)
    idx = 0
    while idx < total:
        raw_msg = messages[idx]
        if not isinstance(raw_msg, Mapping):
            idx += 1
            continue
        current = copy.deepcopy(dict(raw_msg))
        reconciled.append(current)
        if current.get("role") != "assistant":
            idx += 1
            continue

        expected_calls = _extract_tool_calls(current)
        if not expected_calls:
            idx += 1
            continue

        answered_ids: set[str] = set()
        next_idx = idx + 1
        while (
            next_idx < total
            and isinstance(messages[next_idx], Mapping)
            and messages[next_idx].get("role") == "tool"
        ):
            tool_reply = copy.deepcopy(dict(messages[next_idx]))
            reconciled.append(tool_reply)
            raw_reply_id = tool_reply.get("tool_call_id")
            if raw_reply_id is not None:
                reply_id = str(raw_reply_id).strip()
                if reply_id:
                    answered_ids.add(reply_id)
            next_idx += 1

        for call_id, func_name in expected_calls:
            if call_id not in answered_ids:
                reconciled.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": func_name,
                        "content": INTERRUPTED_TOOL_CONTENT,
                    }
                )
        idx = next_idx

    return reconciled


__all__ = [
    "INTERRUPTED_TOOL_CODE",
    "INTERRUPTED_TOOL_CONTENT",
    "INTERRUPTED_TOOL_MESSAGE",
    "reconcile_dangling_tool_calls",
]
