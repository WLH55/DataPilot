"""Shared base exceptions for DataPilot."""

from __future__ import annotations

__all__ = [
    "ConfigurationError",
    "ConflictError",
    "DataObjectExpiredError",
    "DataPilotError",
    "ForbiddenError",
    "NotFoundError",
]


class DataPilotError(Exception):
    """Base exception for DataPilot domain and application errors."""


class NotFoundError(DataPilotError):
    """Raised when a requested resource or version does not exist."""


class ConfigurationError(DataPilotError):
    """Raised when required security or runtime configuration is missing or invalid."""


class ConflictError(DataPilotError):
    """Raised when optimistic locking or concurrent resource state conflicts occur."""


class ForbiddenError(DataPilotError):
    """Raised when a caller is not authorized to access or mutate a resource."""


class DataObjectExpiredError(DataPilotError):
    """Raised when an un-frozen DataObject cache has expired or been evicted."""
