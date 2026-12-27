"""Shared exception types for the DataPilot semantic layer."""

from __future__ import annotations

from collections.abc import Sequence


class PublishError(Exception):
    """Raised when a domain cannot be published due to missing assets or conflicts."""

    def __init__(self, message: str, *, issues: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.issues: tuple[str, ...] = tuple(issues)


class NotFoundError(Exception):
    """Raised when disabling a missing asset or rolling back to a missing release."""
