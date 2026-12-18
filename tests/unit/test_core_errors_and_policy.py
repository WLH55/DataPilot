"""Offline unit tests for core three-tier errors and Fast/Deep harness policies."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    FailureDisposition,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY, HarnessPolicy


def test_error_hierarchy_has_mutually_exclusive_dispositions() -> None:
    """Three error subclasses map cleanly to distinct recovery tiers."""
    transient = RetryableTransientError("LLM_RATE_LIMIT", "Upstream 429 rate limited")
    recoverable = RecoverableToolError(
        "SQL_MISSING_PARTITION",
        "Missing top-level dt partition predicate",
        details={"table": "dws_ads_daily"},
    )
    terminal = FailClosedError("TABLE_FORBIDDEN", "Table access denied")

    errors: list[DataPilotError] = [transient, recoverable, terminal]
    dispositions = [err.disposition for err in errors]
    assert dispositions == [
        FailureDisposition.RETRYABLE_TRANSIENT,
        FailureDisposition.RECOVERABLE_TOOL,
        FailureDisposition.FAIL_CLOSED,
    ]
    assert len(set(dispositions)) == 3
    assert str(recoverable) == "[SQL_MISSING_PARTITION] Missing top-level dt partition predicate"
    assert recoverable.details == {"table": "dws_ads_daily"}


@pytest.mark.parametrize(("code", "message"), [("", "msg"), ("   ", "msg"), ("ERR", "   ")])
def test_error_rejects_blank_code_or_message(code: str, message: str) -> None:
    """Errors require non-empty machine codes and readable messages."""
    with pytest.raises(ValueError, match="non-empty"):
        FailClosedError(code, message)


def test_fast_and_deep_policy_presets_enforce_architecture_invariants() -> None:
    """FAST_POLICY and DEEP_POLICY differ by capability tier while both enforce provenance."""
    assert FAST_POLICY.mode == "fast"
    assert FAST_POLICY.max_steps == 12
    assert FAST_POLICY.max_sql_retries == 3
    assert FAST_POLICY.allow_sandbox is False
    assert FAST_POLICY.require_outline_approval is False
    assert FAST_POLICY.enable_self_judge is False
    assert FAST_POLICY.enforce_number_provenance is True

    assert DEEP_POLICY.mode == "deep"
    assert DEEP_POLICY.max_steps == 25
    assert DEEP_POLICY.max_sql_retries == 3
    assert DEEP_POLICY.allow_sandbox is True
    assert DEEP_POLICY.require_outline_approval is True
    assert DEEP_POLICY.enable_self_judge is True
    assert DEEP_POLICY.enforce_number_provenance is True

    for policy in (FAST_POLICY, DEEP_POLICY):
        assert policy.max_consecutive_invalid_args > 0
        assert policy.max_tool_errors > 0
        assert policy.max_identical_calls > 0
        assert policy.max_consecutive_repeats > 0

    with pytest.raises(ValidationError):
        FAST_POLICY.max_steps = 99  # type: ignore[misc]


def test_policy_rejects_disabled_provenance_and_extra_fields() -> None:
    """Zero-token number provenance cannot be disabled and unknown fields are rejected."""
    base: dict[str, Any] = {
        "mode": "fast",
        "max_steps": 12,
        "allow_sandbox": False,
        "require_outline_approval": False,
        "enable_self_judge": False,
    }
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate({**base, "enforce_number_provenance": False})
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate({**base, "unknown_flag": True})


@pytest.mark.parametrize(
    "field_name",
    [
        "max_steps",
        "max_sql_retries",
        "max_consecutive_invalid_args",
        "max_tool_errors",
        "max_identical_calls",
        "max_consecutive_repeats",
    ],
)
@pytest.mark.parametrize("bad_value", [0, -1])
def test_policy_rejects_non_positive_brake_thresholds(field_name: str, bad_value: int) -> None:
    """All five hard-brake thresholds and SQL retry cap must be strictly positive."""
    payload: dict[str, Any] = {
        "mode": "deep",
        "max_steps": 25,
        "allow_sandbox": True,
        "require_outline_approval": True,
        "enable_self_judge": True,
        field_name: bad_value,
    }
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate(payload)
