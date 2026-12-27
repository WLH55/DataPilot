"""Shared base exceptions for DataPilot."""

from __future__ import annotations


class DataPilotError(Exception):
    """Base exception for DataPilot domain and application errors."""


class NotFoundError(DataPilotError):
    """Raised when a requested resource or version does not exist."""
