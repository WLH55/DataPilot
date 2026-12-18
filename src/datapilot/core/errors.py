"""Structured three-tier error hierarchy for DataPilot."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, ClassVar


class FailureDisposition(StrEnum):
    RETRYABLE_TRANSIENT = "retryable_transient"
    RECOVERABLE_TOOL = "recoverable_tool"
    FAIL_CLOSED = "fail_closed"


class DataPilotError(Exception):
    disposition: ClassVar[FailureDisposition]

    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        clean_code, clean_message = code.strip(), message.strip()
        if not clean_code or not clean_message:
            raise ValueError("Error code and message must be non-empty.")
        self.code = clean_code
        self.message = clean_message
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(f"[{self.code}] {self.message}")


class RetryableTransientError(DataPilotError):
    disposition: ClassVar[FailureDisposition] = FailureDisposition.RETRYABLE_TRANSIENT


class RecoverableToolError(DataPilotError):
    disposition: ClassVar[FailureDisposition] = FailureDisposition.RECOVERABLE_TOOL


class FailClosedError(DataPilotError):
    disposition: ClassVar[FailureDisposition] = FailureDisposition.FAIL_CLOSED
