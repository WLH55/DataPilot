"""Immutable Fast/Deep runtime policies and five hard-brake thresholds."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt


class HarnessPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["fast", "deep"]
    max_steps: PositiveInt
    max_sql_retries: PositiveInt = 3
    max_consecutive_invalid_args: PositiveInt = 2
    max_tool_errors: PositiveInt = 3
    max_identical_calls: PositiveInt = 2
    max_consecutive_repeats: PositiveInt = 2
    allow_sandbox: bool
    require_outline_approval: bool
    enable_self_judge: bool
    enforce_number_provenance: Literal[True] = True


FAST_POLICY = HarnessPolicy(
    mode="fast",
    max_steps=12,
    allow_sandbox=False,
    require_outline_approval=False,
    enable_self_judge=False,
)
DEEP_POLICY = HarnessPolicy(
    mode="deep",
    max_steps=25,
    allow_sandbox=True,
    require_outline_approval=True,
    enable_self_judge=True,
)
