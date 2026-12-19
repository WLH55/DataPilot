"""Pure-function external hard-brake evaluators driven by HarnessPolicy thresholds."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from datapilot.core.policy import HarnessPolicy

BRAKE_MAX_STEPS = "MAX_STEPS_EXCEEDED"
BRAKE_MAX_SQL_RETRIES = "MAX_SQL_RETRIES_EXCEEDED"
BRAKE_MAX_CONSECUTIVE_INVALID_ARGS = "MAX_CONSECUTIVE_INVALID_ARGS_EXCEEDED"
BRAKE_MAX_TOOL_ERRORS = "MAX_TOOL_ERRORS_EXCEEDED"
BRAKE_MAX_IDENTICAL_CALLS = "MAX_IDENTICAL_CALLS_EXCEEDED"
BRAKE_MAX_CONSECUTIVE_REPEATS = "MAX_CONSECUTIVE_REPEATS_EXCEEDED"


class BrakeCheckResult(BaseModel):
    """Deterministic hard-brake evaluation outcome with pure state-counter updates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tripped: bool
    code: str | None = None
    reason: str | None = None
    state_patch: dict[str, Any] = Field(default_factory=dict)


def canonicalize_tool_signature(tool_name: str, arguments: str | Mapping[str, Any]) -> str:
    """Produce a deterministic tool call signature resilient to key order and whitespace."""
    clean_name = tool_name.strip()
    if not clean_name:
        raise ValueError("tool_name must be non-empty.")

    if isinstance(arguments, Mapping):
        canonical_args = json.dumps(
            arguments,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    else:
        stripped = arguments.strip()
        if not stripped:
            canonical_args = "{}"
        else:
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                canonical_args = f"raw:{' '.join(stripped.split())}"
            else:
                canonical_args = json.dumps(
                    parsed,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
    return f"{clean_name}:{canonical_args}"


def evaluate_step_brake(
    policy: HarnessPolicy,
    *,
    step_count: int,
) -> BrakeCheckResult:
    """Increment step counter and trip if next step exceeds policy.max_steps."""
    next_step = step_count + 1
    patch: dict[str, Any] = {"step_count": next_step}
    if next_step > policy.max_steps:
        reason = f"Step count ({next_step}) exceeded policy max_steps ({policy.max_steps})."
        patch["brake_reason"] = f"{BRAKE_MAX_STEPS}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_STEPS,
            reason=reason,
            state_patch=patch,
        )
    return BrakeCheckResult(tripped=False, state_patch=patch)


def evaluate_tool_call_brake(
    policy: HarnessPolicy,
    *,
    tool_name: str,
    arguments: str | Mapping[str, Any],
    call_signature_counts: Mapping[str, int] | None = None,
    last_call_signature: str | None = None,
    consecutive_repeat_count: int = 0,
) -> BrakeCheckResult:
    """Track canonicalized tool calls and trip on identical or consecutive repeat caps."""
    signature = canonicalize_tool_signature(tool_name, arguments)
    updated_counts = dict(call_signature_counts or {})
    next_identical = updated_counts.get(signature, 0) + 1
    updated_counts[signature] = next_identical
    next_consecutive = (consecutive_repeat_count + 1) if last_call_signature == signature else 1

    patch: dict[str, Any] = {
        "call_signature_counts": updated_counts,
        "last_call_signature": signature,
        "consecutive_repeat_count": next_consecutive,
    }
    clean_name = tool_name.strip()
    if next_consecutive > policy.max_consecutive_repeats:
        reason = (
            f"Consecutive repeat of tool call '{clean_name}' ({next_consecutive}) exceeded "
            f"policy max_consecutive_repeats ({policy.max_consecutive_repeats})."
        )
        patch["brake_reason"] = f"{BRAKE_MAX_CONSECUTIVE_REPEATS}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_CONSECUTIVE_REPEATS,
            reason=reason,
            state_patch=patch,
        )
    if next_identical > policy.max_identical_calls:
        reason = (
            f"Identical tool call '{clean_name}' count ({next_identical}) exceeded "
            f"policy max_identical_calls ({policy.max_identical_calls})."
        )
        patch["brake_reason"] = f"{BRAKE_MAX_IDENTICAL_CALLS}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_IDENTICAL_CALLS,
            reason=reason,
            state_patch=patch,
        )
    return BrakeCheckResult(tripped=False, state_patch=patch)


def evaluate_tool_error_brake(
    policy: HarnessPolicy,
    *,
    tool_error_count: int,
    consecutive_invalid_args: int,
    is_invalid_args: bool = False,
    had_error: bool = True,
) -> BrakeCheckResult:
    """Update tool error counters and trip on consecutive invalid args or total tool errors."""
    if not had_error:
        return BrakeCheckResult(
            tripped=False,
            state_patch={
                "tool_error_count": tool_error_count,
                "consecutive_invalid_args": 0,
            },
        )

    next_errors = tool_error_count + 1
    next_invalid = (consecutive_invalid_args + 1) if is_invalid_args else 0
    patch: dict[str, Any] = {
        "tool_error_count": next_errors,
        "consecutive_invalid_args": next_invalid,
    }
    if next_invalid > policy.max_consecutive_invalid_args:
        reason = (
            f"Consecutive invalid tool arguments ({next_invalid}) exceeded "
            f"policy max_consecutive_invalid_args ({policy.max_consecutive_invalid_args})."
        )
        patch["brake_reason"] = f"{BRAKE_MAX_CONSECUTIVE_INVALID_ARGS}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_CONSECUTIVE_INVALID_ARGS,
            reason=reason,
            state_patch=patch,
        )
    if next_errors > policy.max_tool_errors:
        reason = (
            f"Total tool errors ({next_errors}) exceeded "
            f"policy max_tool_errors ({policy.max_tool_errors})."
        )
        patch["brake_reason"] = f"{BRAKE_MAX_TOOL_ERRORS}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_TOOL_ERRORS,
            reason=reason,
            state_patch=patch,
        )
    return BrakeCheckResult(tripped=False, state_patch=patch)


def evaluate_sql_retry_brake(
    policy: HarnessPolicy,
    *,
    sql_retry_count: int,
    succeeded: bool = False,
) -> BrakeCheckResult:
    """Update SQL retry counter and trip when retries exceed policy.max_sql_retries."""
    if succeeded:
        return BrakeCheckResult(tripped=False, state_patch={"sql_retry_count": 0})

    next_retries = sql_retry_count + 1
    patch: dict[str, Any] = {"sql_retry_count": next_retries}
    if next_retries > policy.max_sql_retries:
        reason = (
            f"SQL retry count ({next_retries}) exceeded "
            f"policy max_sql_retries ({policy.max_sql_retries})."
        )
        patch["brake_reason"] = f"{BRAKE_MAX_SQL_RETRIES}: {reason}"
        return BrakeCheckResult(
            tripped=True,
            code=BRAKE_MAX_SQL_RETRIES,
            reason=reason,
            state_patch=patch,
        )
    return BrakeCheckResult(tripped=False, state_patch=patch)


__all__ = [
    "BRAKE_MAX_CONSECUTIVE_INVALID_ARGS",
    "BRAKE_MAX_CONSECUTIVE_REPEATS",
    "BRAKE_MAX_IDENTICAL_CALLS",
    "BRAKE_MAX_SQL_RETRIES",
    "BRAKE_MAX_STEPS",
    "BRAKE_MAX_TOOL_ERRORS",
    "BrakeCheckResult",
    "canonicalize_tool_signature",
    "evaluate_sql_retry_brake",
    "evaluate_step_brake",
    "evaluate_tool_call_brake",
    "evaluate_tool_error_brake",
]
