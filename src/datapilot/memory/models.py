"""Frozen Pydantic v2 contracts for DataObject lineage and scoped user preferences."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


class InvalidationPlan(BaseModel):
    """Deterministic partial invalidation result splitting reusable vs. stale DataObjects."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reusable_ids: tuple[str, ...] = ()
    stale_ids: tuple[str, ...] = ()
    reasons: dict[str, str] = Field(default_factory=dict)


class PreferenceScope(StrEnum):
    USER = "user"
    DEPARTMENT = "department"


class PreferenceStatus(StrEnum):
    PROPOSED = "proposed"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    DORMANT = "dormant"


class PreferenceSourceLevel(StrEnum):
    CURRENT_INSTRUCTION = "current_instruction"
    USER = "user"
    DEPARTMENT = "department"


class UserPreference(BaseModel):
    """Scoped user or department preference governed by explicit confirmation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    scope: PreferenceScope
    owner_id: str
    preference_key: str
    preference_value: Any
    description: str = ""
    status: PreferenceStatus = PreferenceStatus.PROPOSED
    superseded_by: str | None = None
    created_at: datetime
    confirmed_at: datetime | None = None
    last_used_at: datetime
    updated_at: datetime

    @field_validator("id", "owner_id", "preference_key")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return strip_required(value, str(info.field_name))

    @field_validator("description")
    @classmethod
    def _normalize_description(cls, value: str) -> str:
        return value.strip()

    @field_validator("superseded_by")
    @classmethod
    def _validate_superseded_by(cls, value: str | None) -> str | None:
        return strip_required(value, "superseded_by") if value is not None else None


class ResolvedPreference(BaseModel):
    """Effective preference after priority conflict resolution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preference_key: str
    preference_value: Any
    source_level: PreferenceSourceLevel
    preference_id: str | None = None
    description: str = ""

    @field_validator("preference_key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        return strip_required(value, "preference_key")

    @field_validator("description")
    @classmethod
    def _normalize_description(cls, value: str) -> str:
        return value.strip()
