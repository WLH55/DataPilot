"""Semantic-layer specific exception types."""

from __future__ import annotations

from collections.abc import Sequence

from datapilot.core.errors import DataPilotError


class PublishError(DataPilotError):
    """Raised when a domain cannot be published due to missing assets or conflicts."""

    def __init__(self, message: str, *, issues: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.issues: tuple[str, ...] = tuple(issues)


class YamlImportError(DataPilotError):
    """Raised when YAML semantic asset loading or validation fails."""

    def __init__(self, message: str, *, issues: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.issues: tuple[str, ...] = tuple(issues)


class ProposalConflictError(DataPilotError):
    """Raised when approving or rejecting a proposal that is no longer pending."""
