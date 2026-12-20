"""Immutable standard runtime policy and three hard-brake thresholds."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt


class HarnessPolicy(BaseModel):
    """Single immutable runtime policy governing loop brakes and mandatory provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_steps: PositiveInt = 15
    max_sql_retries: PositiveInt = 3
    max_consecutive_repeats: PositiveInt = 2
    enforce_number_provenance: Literal[True] = True


DEFAULT_POLICY = HarnessPolicy()

__all__ = ["DEFAULT_POLICY", "HarnessPolicy"]
