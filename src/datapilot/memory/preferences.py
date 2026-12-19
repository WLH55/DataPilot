"""Explicit-confirmation scoped user/department preference memory and conflict resolver."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, delete, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.db.tables import user_preferences
from datapilot.memory.models import (
    PreferenceScope,
    PreferenceSourceLevel,
    PreferenceStatus,
    ResolvedPreference,
    UserPreference,
    ensure_aware_datetime,
    strip_required,
)

RESERVED_PREFERENCE_NAMESPACES: frozenset[str] = frozenset(
    {
        "metric",
        "metrics",
        "certified_metric",
        "enterprise_metric",
        "rls",
        "rls_policy",
        "security",
        "permission",
        "permissions",
        "acl",
        "pii",
        "guardrail",
        "guardrails",
        "rbac",
    }
)

_NAMESPACE_SPLIT_RE = re.compile(r"[.:/]")
_PREFERENCE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(?:[.:/][a-z0-9][a-z0-9_-]*)*$")
_RESERVED_SEGMENT_PREFIXES: tuple[str, ...] = tuple(
    prefix for ns in sorted(RESERVED_PREFERENCE_NAMESPACES) for prefix in (f"{ns}_", f"{ns}-")
)
_SOURCE_PRIORITY: dict[PreferenceSourceLevel, int] = {
    PreferenceSourceLevel.DEPARTMENT: 1,
    PreferenceSourceLevel.USER: 2,
    PreferenceSourceLevel.CURRENT_INSTRUCTION: 3,
}


def validate_preference_key(preference_key: str) -> str:
    """Normalize key to lowercase, enforce strict grammar, and block reserved namespaces."""
    normalized = strip_required(preference_key, "preference_key").lower()
    for raw_segment in _NAMESPACE_SPLIT_RE.split(normalized):
        segment = raw_segment.strip()
        if not segment:
            continue
        if segment in RESERVED_PREFERENCE_NAMESPACES or segment.startswith(
            _RESERVED_SEGMENT_PREFIXES
        ):
            raise FailClosedError(
                "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC",
                f"Preference key '{normalized}' targets protected namespace '{segment}' "
                "and cannot override enterprise certified metrics or security/RLS policies.",
                details={"preference_key": normalized, "namespace": segment},
            )
    if not _PREFERENCE_KEY_RE.fullmatch(normalized):
        raise FailClosedError(
            "INVALID_PREFERENCE_KEY",
            f"Preference key '{normalized}' must match lowercase identifier grammar "
            "without leading/trailing delimiters or whitespace.",
            details={"preference_key": normalized},
        )
    return normalized


def _row_to_preference(row: Mapping[Any, Any]) -> UserPreference:
    return UserPreference(
        id=str(row["id"]),
        scope=PreferenceScope(row["scope"]),
        owner_id=str(row["owner_id"]),
        preference_key=str(row["preference_key"]),
        preference_value=row["preference_value"],
        description=str(row["description"] or ""),
        status=PreferenceStatus(row["status"]),
        superseded_by=row["superseded_by"],
        created_at=row["created_at"],
        confirmed_at=row["confirmed_at"],
        last_used_at=row["last_used_at"],
        updated_at=row["updated_at"],
    )


def _latest_activity(pref: UserPreference) -> datetime:
    last_used = ensure_aware_datetime(pref.last_used_at)
    if pref.confirmed_at is None:
        return last_used
    confirmed = ensure_aware_datetime(pref.confirmed_at)
    return max(last_used, confirmed)


def _is_dormant(pref: UserPreference, cutoff: datetime) -> bool:
    return _latest_activity(pref) <= cutoff


def _scope_to_source_level(scope: PreferenceScope) -> PreferenceSourceLevel:
    if scope is PreferenceScope.USER:
        return PreferenceSourceLevel.USER
    return PreferenceSourceLevel.DEPARTMENT


def _tie_break_key(pref: UserPreference) -> tuple[datetime, datetime, str]:
    confirmed_or_created = ensure_aware_datetime(pref.confirmed_at or pref.created_at)
    return (confirmed_or_created, ensure_aware_datetime(pref.updated_at), pref.id)


def resolve_preferences(
    active_prefs: Sequence[UserPreference],
    current_instructions: Mapping[str, Any] | None = None,
) -> list[ResolvedPreference]:
    """Resolve preferences with strict priority: current_instruction > user > department."""
    winners: dict[str, ResolvedPreference] = {}
    winner_ranks: dict[str, tuple[int, tuple[datetime, datetime, str]]] = {}

    for pref in active_prefs:
        if pref.status is not PreferenceStatus.ACTIVE:
            continue
        key = validate_preference_key(pref.preference_key)
        level = _scope_to_source_level(pref.scope)
        rank = (_SOURCE_PRIORITY[level], _tie_break_key(pref))
        existing_rank = winner_ranks.get(key)
        if existing_rank is None or rank > existing_rank:
            winner_ranks[key] = rank
            winners[key] = ResolvedPreference(
                preference_key=key,
                preference_value=pref.preference_value,
                source_level=level,
                preference_id=pref.id,
                description=pref.description,
            )

    if current_instructions:
        for raw_key, value in current_instructions.items():
            key = validate_preference_key(raw_key)
            winners[key] = ResolvedPreference(
                preference_key=key,
                preference_value=value,
                source_level=PreferenceSourceLevel.CURRENT_INSTRUCTION,
                preference_id=None,
                description="",
            )

    return [winners[key] for key in sorted(winners)]


def _bound_resolved(
    resolved: list[ResolvedPreference],
    pref_by_id: Mapping[str, UserPreference],
    max_items: int,
) -> list[ResolvedPreference]:
    if len(resolved) <= max_items:
        return resolved

    def _selection_rank(item: ResolvedPreference) -> tuple[int, float, str]:
        priority = _SOURCE_PRIORITY[item.source_level]
        ts = (
            _latest_activity(pref_by_id[item.preference_id]).timestamp()
            if item.preference_id is not None and item.preference_id in pref_by_id
            else float("inf")
        )
        return (-priority, -ts, item.preference_key)

    selected = sorted(resolved, key=_selection_rank)[:max_items]
    return sorted(selected, key=lambda item: item.preference_key)


class PreferenceManager:
    """Manages explicit-confirmation scoped preferences in PG (SQLAlchemy Core) or memory."""

    def __init__(self, engine: AsyncEngine | None = None, *, dormancy_days: int = 90) -> None:
        if dormancy_days <= 0:
            raise ValueError("dormancy_days must be positive.")
        self._engine = engine
        self._dormancy_days = dormancy_days
        self._records: dict[str, UserPreference] = {}

    async def propose(
        self,
        scope: PreferenceScope,
        owner_id: str,
        preference_key: str,
        preference_value: Any,
        *,
        description: str = "",
        now: datetime | None = None,
    ) -> UserPreference:
        """Propose a new preference (`status='proposed'`); blocks reserved namespaces."""
        clean_owner = strip_required(owner_id, "owner_id")
        clean_key = validate_preference_key(preference_key)
        clean_desc = description.strip()
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)

        pref = UserPreference(
            id=str(uuid.uuid4()),
            scope=scope,
            owner_id=clean_owner,
            preference_key=clean_key,
            preference_value=preference_value,
            description=clean_desc,
            status=PreferenceStatus.PROPOSED,
            superseded_by=None,
            created_at=ref_now,
            confirmed_at=None,
            last_used_at=ref_now,
            updated_at=ref_now,
        )
        if self._engine is None:
            self._records[pref.id] = pref
            return pref

        stmt = (
            insert(user_preferences)
            .values(
                id=pref.id,
                scope=pref.scope.value,
                owner_id=pref.owner_id,
                preference_key=pref.preference_key,
                preference_value=pref.preference_value,
                description=pref.description,
                status=pref.status.value,
                superseded_by=None,
                created_at=pref.created_at,
                confirmed_at=None,
                last_used_at=pref.last_used_at,
                updated_at=pref.updated_at,
            )
            .returning(user_preferences)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_preference(row)

    async def confirm(
        self,
        preference_id: str,
        *,
        now: datetime | None = None,
    ) -> UserPreference:
        """Atomically supersede any prior active key in scope and activate the target."""
        clean_id = strip_required(preference_id, "preference_id")
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)

        if self._engine is None:
            target = self._records.get(clean_id)
            if target is None:
                raise RecoverableToolError(
                    "PREFERENCE_NOT_FOUND", f"Preference '{clean_id}' does not exist."
                )
            canonical_key = validate_preference_key(target.preference_key)
            if target.status is PreferenceStatus.SUPERSEDED:
                raise RecoverableToolError(
                    "PREFERENCE_SUPERSEDED",
                    f"Superseded preference '{clean_id}' cannot be re-confirmed.",
                )
            for other_id, other in list(self._records.items()):
                if (
                    other_id != clean_id
                    and other.scope is target.scope
                    and other.owner_id == target.owner_id
                    and other.preference_key.lower() == canonical_key
                    and other.status is PreferenceStatus.ACTIVE
                ):
                    self._records[other_id] = other.model_copy(
                        update={
                            "status": PreferenceStatus.SUPERSEDED,
                            "superseded_by": clean_id,
                            "updated_at": ref_now,
                        }
                    )
            activated = target.model_copy(
                update={
                    "preference_key": canonical_key,
                    "status": PreferenceStatus.ACTIVE,
                    "superseded_by": None,
                    "confirmed_at": ref_now,
                    "last_used_at": ref_now,
                    "updated_at": ref_now,
                }
            )
            self._records[clean_id] = activated
            return activated

        async with self._engine.begin() as conn:
            target_row = (
                (
                    await conn.execute(
                        select(user_preferences)
                        .where(user_preferences.c.id == clean_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if target_row is None:
                raise RecoverableToolError(
                    "PREFERENCE_NOT_FOUND", f"Preference '{clean_id}' does not exist."
                )
            target = _row_to_preference(target_row)
            canonical_key = validate_preference_key(target.preference_key)
            if target.status is PreferenceStatus.SUPERSEDED:
                raise RecoverableToolError(
                    "PREFERENCE_SUPERSEDED",
                    f"Superseded preference '{clean_id}' cannot be re-confirmed.",
                )
            # Supersede any prior active row BEFORE activating target to satisfy partial unique idx.
            await conn.execute(
                update(user_preferences)
                .where(
                    user_preferences.c.scope == target.scope.value,
                    user_preferences.c.owner_id == target.owner_id,
                    func.lower(user_preferences.c.preference_key) == canonical_key,
                    user_preferences.c.status == PreferenceStatus.ACTIVE.value,
                    user_preferences.c.id != clean_id,
                )
                .values(
                    status=PreferenceStatus.SUPERSEDED.value,
                    superseded_by=clean_id,
                    updated_at=ref_now,
                )
            )
            activated_row = (
                (
                    await conn.execute(
                        update(user_preferences)
                        .where(user_preferences.c.id == clean_id)
                        .values(
                            preference_key=canonical_key,
                            status=PreferenceStatus.ACTIVE.value,
                            superseded_by=None,
                            confirmed_at=ref_now,
                            last_used_at=ref_now,
                            updated_at=ref_now,
                        )
                        .returning(user_preferences)
                    )
                )
                .mappings()
                .one()
            )
        return _row_to_preference(activated_row)

    async def get(self, preference_id: str) -> UserPreference | None:
        """Fetch a single preference record by ID."""
        clean_id = strip_required(preference_id, "preference_id")
        if self._engine is None:
            return self._records.get(clean_id)

        stmt = select(user_preferences).where(user_preferences.c.id == clean_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_preference(row) if row is not None else None

    async def deactivate(
        self,
        preference_id: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Transition an active or proposed preference to `dormant`."""
        clean_id = strip_required(preference_id, "preference_id")
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)

        if self._engine is None:
            existing = self._records.get(clean_id)
            if existing is None or existing.status not in (
                PreferenceStatus.ACTIVE,
                PreferenceStatus.PROPOSED,
            ):
                return False
            self._records[clean_id] = existing.model_copy(
                update={"status": PreferenceStatus.DORMANT, "updated_at": ref_now}
            )
            return True

        stmt = (
            update(user_preferences)
            .where(
                user_preferences.c.id == clean_id,
                user_preferences.c.status.in_(
                    (PreferenceStatus.ACTIVE.value, PreferenceStatus.PROPOSED.value)
                ),
            )
            .values(status=PreferenceStatus.DORMANT.value, updated_at=ref_now)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0) > 0

    async def delete(self, preference_id: str) -> bool:
        """Permanently delete a preference record by ID."""
        clean_id = strip_required(preference_id, "preference_id")
        if self._engine is None:
            return self._records.pop(clean_id, None) is not None

        stmt = delete(user_preferences).where(user_preferences.c.id == clean_id)
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0) > 0

    async def list_scoped_preferences(
        self,
        scope: PreferenceScope,
        owner_id: str,
        *,
        statuses: Sequence[PreferenceStatus] | None = None,
        limit: int = 100,
    ) -> list[UserPreference]:
        """List persisted preferences for one scope/owner ordered newest-updated first."""
        clean_owner = strip_required(owner_id, "owner_id")
        if limit < 1:
            raise ValueError("limit must be >= 1.")
        status_set = frozenset(statuses) if statuses is not None else None
        if status_set is not None and not status_set:
            return []

        if self._engine is None:
            matched = [
                pref
                for pref in self._records.values()
                if pref.scope is scope
                and pref.owner_id == clean_owner
                and (status_set is None or pref.status in status_set)
            ]
            matched.sort(
                key=lambda pref: (
                    -ensure_aware_datetime(pref.updated_at).timestamp(),
                    pref.preference_key,
                    pref.id,
                )
            )
            return matched[:limit]

        conditions: list[Any] = [
            user_preferences.c.scope == scope.value,
            user_preferences.c.owner_id == clean_owner,
        ]
        if status_set is not None:
            conditions.append(user_preferences.c.status.in_(sorted(st.value for st in status_set)))
        stmt = (
            select(user_preferences)
            .where(*conditions)
            .order_by(
                user_preferences.c.updated_at.desc(),
                user_preferences.c.preference_key.asc(),
                user_preferences.c.id.asc(),
            )
            .limit(limit)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_preference(row) for row in rows]

    async def load_active_preferences(
        self,
        user_id: str,
        department_id: str | None = None,
        *,
        current_instructions: Mapping[str, Any] | None = None,
        max_items: int = 20,
        now: datetime | None = None,
    ) -> list[ResolvedPreference]:
        """Load bounded active user/department preferences, apply dormancy, and resolve."""
        clean_user = strip_required(user_id, "user_id")
        clean_dept = department_id.strip() if department_id is not None else None
        if clean_dept == "":
            clean_dept = None
        if max_items < 1:
            raise ValueError("max_items must be >= 1.")

        validated_instructions = (
            {validate_preference_key(k): v for k, v in current_instructions.items()}
            if current_instructions
            else None
        )
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)
        dormancy_cutoff = ref_now - timedelta(days=self._dormancy_days)

        if self._engine is None:
            fresh_active: list[UserPreference] = []
            for pref_id, pref in list(self._records.items()):
                if pref.status is not PreferenceStatus.ACTIVE:
                    continue
                in_scope = (pref.scope is PreferenceScope.USER and pref.owner_id == clean_user) or (
                    clean_dept is not None
                    and pref.scope is PreferenceScope.DEPARTMENT
                    and pref.owner_id == clean_dept
                )
                if not in_scope:
                    continue
                if _is_dormant(pref, dormancy_cutoff):
                    self._records[pref_id] = pref.model_copy(
                        update={"status": PreferenceStatus.DORMANT, "updated_at": ref_now}
                    )
                else:
                    fresh_active.append(pref)

            resolved = resolve_preferences(fresh_active, validated_instructions)
            bounded = _bound_resolved(
                resolved,
                {pref.id: pref for pref in fresh_active},
                max_items,
            )
            for item in bounded:
                if item.preference_id is not None:
                    self._records[item.preference_id] = self._records[
                        item.preference_id
                    ].model_copy(update={"last_used_at": ref_now})
            return bounded

        user_cond = and_(
            user_preferences.c.scope == PreferenceScope.USER.value,
            user_preferences.c.owner_id == clean_user,
        )
        if clean_dept is not None:
            dept_cond = and_(
                user_preferences.c.scope == PreferenceScope.DEPARTMENT.value,
                user_preferences.c.owner_id == clean_dept,
            )
            scope_filter: Any = or_(user_cond, dept_cond)
        else:
            scope_filter = user_cond

        async with self._engine.begin() as conn:
            await conn.execute(
                update(user_preferences)
                .where(
                    scope_filter,
                    user_preferences.c.status == PreferenceStatus.ACTIVE.value,
                    user_preferences.c.last_used_at <= dormancy_cutoff,
                    or_(
                        user_preferences.c.confirmed_at.is_(None),
                        user_preferences.c.confirmed_at <= dormancy_cutoff,
                    ),
                )
                .values(status=PreferenceStatus.DORMANT.value, updated_at=ref_now)
            )
            scope_rank = case(
                (user_preferences.c.scope == PreferenceScope.USER.value, 0),
                else_=1,
            )
            rows = (
                (
                    await conn.execute(
                        select(user_preferences)
                        .where(
                            scope_filter,
                            user_preferences.c.status == PreferenceStatus.ACTIVE.value,
                        )
                        .order_by(
                            scope_rank.asc(),
                            user_preferences.c.last_used_at.desc(),
                            user_preferences.c.preference_key.asc(),
                        )
                        .limit(max_items * 2)
                    )
                )
                .mappings()
                .all()
            )
            active_prefs = [_row_to_preference(row) for row in rows]
            resolved = resolve_preferences(active_prefs, validated_instructions)
            bounded = _bound_resolved(
                resolved,
                {pref.id: pref for pref in active_prefs},
                max_items,
            )
            used_ids = [item.preference_id for item in bounded if item.preference_id is not None]
            if used_ids:
                await conn.execute(
                    update(user_preferences)
                    .where(user_preferences.c.id.in_(used_ids))
                    .values(last_used_at=ref_now)
                )
        return bounded
