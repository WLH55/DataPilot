"""Three-tier 60% context budget compactor preserving protected semantic buckets verbatim."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from datapilot.agent.prompt import build_rolling_summary_message
from datapilot.agent.state import LlmRouterProtocol
from datapilot.core.errors import DataPilotError
from datapilot.llm.config import ModelRole
from datapilot.llm.tokens import (
    DEFAULT_FOLD_THRESHOLD_RATIO,
    ContextBudgetStatus,
    TokenCounter,
    check_context_budget,
)

type CompactionTier = Literal["none", "observation_masking", "rolling_summary"]

MASKED_TOOL_PREFIX = "[Masked tool output:"
DEFAULT_RECENT_TURNS_TO_KEEP = 3
DEFAULT_MASK_TOOL_CHAR_THRESHOLD = 240

_OBJ_ID_RE = re.compile(r"\bobj_[A-Za-z0-9_-]+\b")
_ERROR_CODE_RE = re.compile(r"\b[A-Z][A-Z0-9_]{3,}\b")

_TIER3_SUMMARY_SYSTEM_PROMPT = (
    "You compress older DataPilot conversation turns into a concise, factual rolling memo.\n"
    "Preserve every still-relevant constraint, dataset identifier, verified number, and open "
    "task while dropping redundant prose and superseded error logs.\n"
    "Output MUST strictly contain these four Markdown sections in order:\n"
    "## Confirmed Constraints\n"
    "## Live DataObjects\n"
    "## Verified Findings\n"
    "## Open Todos"
)


class CompactionResult(BaseModel):
    """Structured outcome of evaluating and optionally compacting compressible history."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    compacted: bool
    tier: CompactionTier
    history_messages: tuple[dict[str, Any], ...]
    rolling_summary: str = ""
    masked_message_count: int = Field(default=0, ge=0)
    summarized_message_count: int = Field(default=0, ge=0)
    budget_before: ContextBudgetStatus
    budget_after: ContextBudgetStatus
    prompt_tokens_used: int = Field(default=0, ge=0)
    completion_tokens_used: int = Field(default=0, ge=0)


def _extract_column_names(raw_columns: Any) -> list[str]:
    if not isinstance(raw_columns, Sequence) or isinstance(raw_columns, (str, bytes)):
        return []
    names: list[str] = []
    for item in raw_columns:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, Mapping):
            col = item.get("name") or item.get("column_name")
            if isinstance(col, str) and col.strip():
                names.append(col.strip())
    return names[:12]


def _summarize_tool_observation(message: Mapping[str, Any]) -> str:
    """Create a deterministic single-line anchor preserving obj_id, counts, columns, or codes."""
    tool_name = str(message.get("name") or "tool").strip() or "tool"
    content = str(message.get("content") or "")
    parts: list[str] = [f"{MASKED_TOOL_PREFIX} {tool_name}"]

    parsed: Any = None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, Mapping):
        raw_meta = parsed.get("meta")
        meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
        raw_data_obj = parsed.get("data_object")
        data_obj: Mapping[str, Any] = raw_data_obj if isinstance(raw_data_obj, Mapping) else {}
        obj_id = parsed.get("obj_id") or meta.get("obj_id") or data_obj.get("obj_id")
        row_count = parsed.get("row_count")
        if row_count is None:
            row_count = meta.get("row_count")
        if row_count is None:
            row_count = data_obj.get("row_count")
        columns = _extract_column_names(
            parsed.get("columns") or meta.get("columns") or data_obj.get("columns")
        )
        status = parsed.get("status")
        error_code = parsed.get("error_code") or parsed.get("code")
        skill_key = parsed.get("skill_key")
        chart_type = parsed.get("chart_type")
        pref_key = parsed.get("preference_key")

        if status is not None:
            parts.append(f"status={status}")
        if error_code:
            parts.append(f"code={error_code}")
        if obj_id:
            parts.append(f"obj_id={obj_id}")
        if row_count is not None:
            parts.append(f"row_count={row_count}")
        if columns:
            parts.append(f"columns={','.join(columns)}")
        if skill_key:
            parts.append(f"skill_key={skill_key}")
        if chart_type:
            parts.append(f"chart_type={chart_type}")
        if pref_key:
            parts.append(f"preference_key={pref_key}")

        for collection_key in ("tables", "metrics", "rules", "events"):
            val = parsed.get(collection_key)
            if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                parts.append(f"{collection_key}={len(val)}")

        err_msg = parsed.get("error") or parsed.get("message")
        if (error_code or status == "error") and isinstance(err_msg, str) and err_msg.strip():
            snippet = " ".join(err_msg.split())[:100]
            parts.append(f"note={snippet}")
        elif len(parts) == 1:
            parts.append(f"keys={','.join(sorted(str(k) for k in parsed)[:8])}")
            parts.append(f"chars={len(content)}")
    else:
        obj_matches = sorted(set(_OBJ_ID_RE.findall(content)))
        if obj_matches:
            parts.append(f"obj_id={','.join(obj_matches[:4])}")
        code_matches = _ERROR_CODE_RE.findall(content)
        if code_matches:
            parts.append(f"code={code_matches[0]}")
        snippet = " ".join(content.split())[:80]
        parts.append(f"chars={len(content)}")
        if snippet:
            parts.append(f"preview={snippet}")

    single_line = " | ".join(parts).replace("\r", " ").replace("\n", " ") + "]"
    return single_line


def _split_user_turns(messages: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages into user-initiated turns without splitting assistant+tool sequences."""
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("role") == "user" and current:
            turns.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        turns.append(current)
    return turns


def _split_atomic_steps(messages: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages into indivisible exchange units keeping assistant+tool calls paired."""
    steps: list[list[dict[str, Any]]] = []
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
            steps.append(group)
            idx = next_idx
        else:
            steps.append([msg])
            idx += 1
    return steps


def _partition_history(
    messages: Sequence[dict[str, Any]],
    recent_turns_to_keep: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split history into (older_chronological, pinned_for_tier3, recent_messages).

    - ``older_chronological`` preserves exact original ordering for in-place Tier 2 masking.
    - ``pinned_for_tier3`` holds at most the active ``user`` message when falling back to
      atomic ReAct steps inside a single user turn, so Tier 3 never drops the active question.
    - Multi-turn dialogues (> recent_turns_to_keep user turns) preserve the last
      ``recent_turns_to_keep`` full user turns verbatim (``pinned_for_tier3 == []``).
    """
    if not messages or recent_turns_to_keep <= 0:
        return list(messages), [], []

    user_turns = _split_user_turns(messages)
    user_turn_count = sum(1 for turn in user_turns if turn and turn[0].get("role") == "user")
    if user_turn_count > recent_turns_to_keep:
        split_at = len(user_turns) - recent_turns_to_keep
        older = [msg for turn in user_turns[:split_at] for msg in turn]
        recent = [msg for turn in user_turns[split_at:] for msg in turn]
        return older, [], recent

    steps = _split_atomic_steps(messages)
    if len(steps) <= recent_turns_to_keep:
        return [], [], list(messages)

    split_at = len(steps) - recent_turns_to_keep
    older_steps = steps[:split_at]
    recent = [msg for step in steps[split_at:] for msg in step]

    # Pin the latest user message in older_steps (if any) so Tier 3 preserves the active question.
    last_user_step_idx: int | None = None
    for idx, step in enumerate(older_steps):
        if len(step) == 1 and step[0].get("role") == "user":
            last_user_step_idx = idx

    older_chronological = [msg for step in older_steps for msg in step]
    if last_user_step_idx is not None:
        pinned = list(older_steps[last_user_step_idx])
        if len(older_chronological) <= len(pinned):
            return [], [], list(messages)
        return older_chronological, pinned, recent

    return older_chronological, [], recent


def _format_messages_for_summary(messages: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "unknown")
        name = msg.get("name")
        header = f"{role}({name})" if name else role
        content = str(msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            calls_json = json.dumps(tool_calls, ensure_ascii=False)
            content = f"{content} | tool_calls={calls_json}" if content else calls_json
        lines.append(f"[{header}]: {content}")
    return "\n".join(lines)


class ContextCompactor:
    """Enforce 60% context budget with Tier 2 0-Token masking and Tier 3 Fast rolling summary."""

    def __init__(
        self,
        token_counter: TokenCounter | None = None,
        fold_threshold_ratio: float = DEFAULT_FOLD_THRESHOLD_RATIO,
        recent_turns_to_keep: int = DEFAULT_RECENT_TURNS_TO_KEEP,
        mask_tool_char_threshold: int = DEFAULT_MASK_TOOL_CHAR_THRESHOLD,
    ) -> None:
        if not (0.0 < fold_threshold_ratio <= 1.0):
            raise ValueError("fold_threshold_ratio must be in (0.0, 1.0].")
        if recent_turns_to_keep < 1:
            raise ValueError("recent_turns_to_keep must be at least 1.")
        if mask_tool_char_threshold < 1:
            raise ValueError("mask_tool_char_threshold must be positive.")
        self._token_counter = token_counter if token_counter is not None else TokenCounter()
        self._fold_threshold_ratio = fold_threshold_ratio
        self._recent_turns_to_keep = recent_turns_to_keep
        self._mask_tool_char_threshold = mask_tool_char_threshold

    def _count_history_tokens(
        self,
        history_messages: Sequence[Mapping[str, Any]],
        rolling_summary: str,
        model: str | None,
    ) -> int:
        bucket: list[Mapping[str, Any]] = []
        summary_msg = build_rolling_summary_message(rolling_summary)
        if summary_msg is not None:
            bucket.append(summary_msg)
        bucket.extend(history_messages)
        return self._token_counter.count_messages(bucket, model=model)

    async def compact(
        self,
        *,
        protected_messages: Sequence[Mapping[str, Any]],
        history_messages: Sequence[Mapping[str, Any]],
        max_context_tokens: int,
        rolling_summary: str = "",
        llm_router: LlmRouterProtocol | None = None,
        model: str | None = None,
    ) -> CompactionResult:
        """Evaluate context budget and compact old history without touching protected messages."""
        copied_history = [copy.deepcopy(dict(msg)) for msg in history_messages]
        protected_tokens = self._token_counter.count_messages(protected_messages, model=model)
        history_tokens = self._count_history_tokens(copied_history, rolling_summary, model)
        budget_before = check_context_budget(
            protected_tokens,
            history_tokens,
            max_context_tokens,
            fold_threshold_ratio=self._fold_threshold_ratio,
        )

        if not budget_before.should_fold:
            return CompactionResult(
                compacted=False,
                tier="none",
                history_messages=tuple(copied_history),
                rolling_summary=rolling_summary,
                budget_before=budget_before,
                budget_after=budget_before,
            )

        older, pinned, recent = _partition_history(copied_history, self._recent_turns_to_keep)
        if not older:
            return CompactionResult(
                compacted=False,
                tier="none",
                history_messages=tuple(copied_history),
                rolling_summary=rolling_summary,
                budget_before=budget_before,
                budget_after=budget_before,
            )

        # Tier 2: 0-Token deterministic observation masking on older tool replies only.
        masked_count = 0
        masked_older: list[dict[str, Any]] = []
        for msg in older:
            if msg.get("role") == "tool":
                raw_content = str(msg.get("content") or "")
                should_mask = len(
                    raw_content
                ) >= self._mask_tool_char_threshold and not raw_content.startswith(
                    MASKED_TOOL_PREFIX
                )
                if should_mask:
                    anchor = _summarize_tool_observation(msg)
                    if len(anchor) < len(raw_content):
                        msg = {**msg, "content": anchor}
                        masked_count += 1
            masked_older.append(msg)

        after_t2_messages = [*masked_older, *recent]
        t2_history_tokens = self._count_history_tokens(after_t2_messages, rolling_summary, model)
        budget_after_t2 = check_context_budget(
            protected_tokens,
            t2_history_tokens,
            max_context_tokens,
            fold_threshold_ratio=self._fold_threshold_ratio,
        )

        if not budget_after_t2.should_fold or llm_router is None:
            tier: CompactionTier = "observation_masking" if masked_count > 0 else "none"
            return CompactionResult(
                compacted=masked_count > 0,
                tier=tier,
                history_messages=tuple(after_t2_messages),
                rolling_summary=rolling_summary,
                masked_message_count=masked_count,
                budget_before=budget_before,
                budget_after=budget_after_t2,
            )

        # Tier 3: Escalate to ModelRole.FAST structured rolling summary over masked older turns.
        user_sections: list[str] = []
        if rolling_summary.strip():
            user_sections.append(f"Existing rolling summary:\n{rolling_summary.strip()}")
        user_sections.append(
            "Older conversation turns to fold into the updated rolling summary:\n"
            + _format_messages_for_summary(masked_older)
        )
        summary_messages = [
            {"role": "system", "content": _TIER3_SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]
        try:
            completion = await llm_router.chat(
                ModelRole.FAST,
                summary_messages,
                temperature=0.0,
            )
        except (DataPilotError, TimeoutError, ConnectionError, OSError, RuntimeError):
            tier = "observation_masking" if masked_count > 0 else "none"
            return CompactionResult(
                compacted=masked_count > 0,
                tier=tier,
                history_messages=tuple(after_t2_messages),
                rolling_summary=rolling_summary,
                masked_message_count=masked_count,
                budget_before=budget_before,
                budget_after=budget_after_t2,
            )
        updated_summary = completion.content.strip()
        if not updated_summary:
            tier = "observation_masking" if masked_count > 0 else "none"
            return CompactionResult(
                compacted=masked_count > 0,
                tier=tier,
                history_messages=tuple(after_t2_messages),
                rolling_summary=rolling_summary,
                masked_message_count=masked_count,
                budget_before=budget_before,
                budget_after=budget_after_t2,
                prompt_tokens_used=completion.prompt_tokens,
                completion_tokens_used=completion.completion_tokens,
            )

        after_t3_messages = [*pinned, *recent]
        t3_history_tokens = self._count_history_tokens(after_t3_messages, updated_summary, model)
        budget_after_t3 = check_context_budget(
            protected_tokens,
            t3_history_tokens,
            max_context_tokens,
            fold_threshold_ratio=self._fold_threshold_ratio,
        )
        return CompactionResult(
            compacted=True,
            tier="rolling_summary",
            history_messages=tuple(after_t3_messages),
            rolling_summary=updated_summary,
            masked_message_count=masked_count,
            summarized_message_count=len(masked_older) - len(pinned),
            budget_before=budget_before,
            budget_after=budget_after_t3,
            prompt_tokens_used=completion.prompt_tokens,
            completion_tokens_used=completion.completion_tokens,
        )


__all__ = [
    "CompactionResult",
    "CompactionTier",
    "ContextCompactor",
    "DEFAULT_MASK_TOOL_CHAR_THRESHOLD",
    "DEFAULT_RECENT_TURNS_TO_KEEP",
    "MASKED_TOOL_PREFIX",
]
