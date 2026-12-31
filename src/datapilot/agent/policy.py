"""External hard-brake policy and deterministic loop-guard pure functions."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from datapilot.core.contracts import ExecutionMode

BrakeReason = Literal[
    "max_steps",
    "max_sql_retries",
    "max_consecutive_invalid_args",
    "max_duplicate_tool_calls",
    "max_tool_errors",
]

__all__ = [
    "BrakeDecision",
    "BrakeReason",
    "DeepPolicy",
    "FastPolicy",
    "HarnessPolicy",
    "LoopCounters",
    "canonical_tool_signature",
    "check_hard_brakes",
]


@dataclass(frozen=True, slots=True)
class HarnessPolicy:
    """Base hard execution limits shared by Fast and Deep execution policies."""

    mode: ExecutionMode = "fast"
    max_steps: int = 12
    max_sql_retries: int = 3
    max_consecutive_invalid_args: int = 3
    max_duplicate_tool_calls: int = 2
    max_tool_errors: int = 5
    max_grounding_retries: int = 1
    max_judge_revisions: int = 0
    max_judge_revision_steps: int = 5


@dataclass(frozen=True, slots=True)
class FastPolicy(HarnessPolicy):
    """Hard execution limits for Fast Path single-turn queries."""

    mode: ExecutionMode = "fast"
    max_steps: int = 12
    max_sql_retries: int = 3


@dataclass(frozen=True, slots=True)
class DeepPolicy(HarnessPolicy):
    """Expanded execution limits for multi-step deep attribution and report generation."""

    mode: ExecutionMode = "deep"
    max_steps: int = 25
    max_sql_retries: int = 5
    max_judge_revisions: int = 1


@dataclass(slots=True)
class LoopCounters:
    """Mutable per-turn counters inspected by external hard brakes before every LLM call."""

    steps: int = 0
    sql_failures: int = 0
    consecutive_invalid_args: int = 0
    call_signature_counts: dict[str, int] = field(default_factory=dict)
    tool_error_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BrakeDecision:
    """Outcome of external hard-brake evaluation."""

    triggered: bool
    reason: BrakeReason | None = None
    message: str = ""


def canonical_tool_signature(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """Build a canonical signature for detecting repeated identical tool invocations."""
    normalized = json.dumps(
        dict(arguments),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return f"{tool_name}:{normalized}"


def check_hard_brakes(counters: LoopCounters, policy: HarnessPolicy) -> BrakeDecision:
    """Evaluate all 5 external hard brakes purely from loop counters and policy."""
    if counters.steps >= policy.max_steps:
        return BrakeDecision(
            triggered=True,
            reason="max_steps",
            message=f"已达到单轮最大推理步数上限 ({policy.max_steps} 步)，已安全停止",
        )
    if counters.sql_failures > policy.max_sql_retries:
        return BrakeDecision(
            triggered=True,
            reason="max_sql_retries",
            message=f"SQL 校验或执行失败已超过重试上限 ({policy.max_sql_retries} 次)，已安全停止",
        )
    if counters.consecutive_invalid_args >= policy.max_consecutive_invalid_args:
        return BrakeDecision(
            triggered=True,
            reason="max_consecutive_invalid_args",
            message=(
                f"连续 {counters.consecutive_invalid_args} 次出现非法工具参数"
                f"（上限 {policy.max_consecutive_invalid_args} 次），已安全停止"
            ),
        )
    for sig, count in counters.call_signature_counts.items():
        if count > policy.max_duplicate_tool_calls:
            tool_name = sig.split(":", 1)[0]
            return BrakeDecision(
                triggered=True,
                reason="max_duplicate_tool_calls",
                message=(
                    f"工具 '{tool_name}' 以完全相同参数重复调用 {count} 次"
                    f"（上限 {policy.max_duplicate_tool_calls} 次），已安全停止"
                ),
            )
    for tool_name, err_count in counters.tool_error_counts.items():
        if err_count > policy.max_tool_errors:
            return BrakeDecision(
                triggered=True,
                reason="max_tool_errors",
                message=(
                    f"工具 '{tool_name}' 累计异常 {err_count} 次"
                    f"（上限 {policy.max_tool_errors} 次），已安全停止"
                ),
            )
    return BrakeDecision(triggered=False)
