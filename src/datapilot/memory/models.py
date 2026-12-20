"""Frozen Pydantic v2 contracts for DataObject lineage."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator

from datapilot.core.contracts import DataObjectMeta


def strip_required(value: str, field_name: str) -> str:
    """Strip whitespace and reject empty required identifiers."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


def ensure_aware_datetime(value: datetime) -> datetime:
    """Ensure a datetime is timezone-aware, treating naive timestamps as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class LineageStatus(StrEnum):
    ACTIVE = "active"
    STALE = "stale"
    EXPIRED = "expired"


class LineageRecord(BaseModel):
    """Persisted lineage record for a materialized DataObject."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    meta: DataObjectMeta
    session_id: str
    user_id: str = ""
    status: LineageStatus = LineageStatus.ACTIVE
    stale_reason: str | None = None
    expires_at: datetime

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str) -> str:
        return strip_required(value, "session_id")

    @field_validator("user_id")
    @classmethod
    def _normalize_user_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("stale_reason")
    @classmethod
    def _normalize_stale_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None
