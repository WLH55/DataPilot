"""Offline unit tests for core three-tier errors and the single HarnessPolicy."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    FailureDisposition,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.policy import DEFAULT_POLICY, HarnessPolicy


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


def test_default_policy_exposes_three_brakes_and_is_immutable() -> None:
    """DEFAULT_POLICY enforces the three hard brakes and mandatory 0-Token provenance."""
    assert DEFAULT_POLICY.max_steps == 15
    assert DEFAULT_POLICY.max_sql_retries == 3
    assert DEFAULT_POLICY.max_consecutive_repeats == 2
    assert DEFAULT_POLICY.enforce_number_provenance is True

    with pytest.raises(ValidationError):
        DEFAULT_POLICY.max_steps = 99  # type: ignore[misc]


def test_policy_rejects_disabled_provenance_and_extra_fields() -> None:
    """Zero-token number provenance cannot be disabled and legacy/unknown fields are rejected."""
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate({"enforce_number_provenance": False})
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate({"unknown_flag": True})
    for removed in (
        "mode",
        "max_tool_errors",
        "max_identical_calls",
        "max_consecutive_invalid_args",
    ):
        with pytest.raises(ValidationError):
            HarnessPolicy.model_validate({removed: 3})


@pytest.mark.parametrize(
    "field_name",
    ["max_steps", "max_sql_retries", "max_consecutive_repeats"],
)
@pytest.mark.parametrize("bad_value", [0, -1])
def test_policy_rejects_non_positive_brake_thresholds(field_name: str, bad_value: int) -> None:
    """All three hard-brake thresholds must be strictly positive."""
    with pytest.raises(ValidationError):
        HarnessPolicy.model_validate({field_name: bad_value})
