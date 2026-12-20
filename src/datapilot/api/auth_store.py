"""PostgreSQL 17 (SQLAlchemy 2.0 Core) repository for users and opaque sessions."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.auth import (
    generate_session_token,
    hash_session_token,
    normalize_email,
)
from datapilot.api.rbac import UserRecord, UserStatus
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.db.tables import user_sessions, users
from datapilot.memory.models import ensure_aware_datetime


def now_utc(now: datetime | None = None) -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return ensure_aware_datetime(now) if now is not None else datetime.now(UTC)


def strip_required(value: str, field_name: str) -> str:
    """Strip whitespace and fail loudly on empty required strings."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


def validate_pagination(limit: int, offset: int, *, max_limit: int = 5000) -> tuple[int, int]:
    """Validate list pagination boundaries."""
    if offset < 0:
        raise ValueError("offset must be >= 0.")
    if limit < 1 or limit > max_limit:
        raise ValueError(f"limit must be between 1 and {max_limit}.")
    return limit, offset


class UserSessionRecord(BaseModel):
    """Persisted opaque session metadata (stores SHA-256 hash only)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token_hash: str
    user_id: str
    expires_at: datetime
    revoked_at: datetime | None = None
    last_seen_at: datetime
    user_agent: str = ""
    ip_addr: str = ""
    created_at: datetime

    @field_validator("expires_at", "last_seen_at", "created_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)

    @field_validator("revoked_at")
    @classmethod
    def _norm_opt_ts(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


class DemoAccountHint(BaseModel):
    """Non-secret dev/test quick-fill demo account descriptor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: str
    display_name: str
    role_label: str
    scope_summary: str
    password_hint: str


def row_to_user(row: Mapping[Any, Any]) -> UserRecord:
    """Convert a SQLAlchemy users row mapping into UserRecord."""
    return UserRecord(
        id=str(row["id"]),
        email=str(row["email"]),
        display_name=str(row["display_name"]),
        dept_id=str(row["dept_id"] or ""),
        requested_dept=str(row["requested_dept"] or ""),
        apply_reason=str(row["apply_reason"] or ""),
        is_admin=bool(row["is_admin"]),
        status=row["status"],
        approved_by=row["approved_by"],
        approved_at=row["approved_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_session(row: Mapping[Any, Any]) -> UserSessionRecord:
    return UserSessionRecord(
        token_hash=str(row["token_hash"]),
        user_id=str(row["user_id"]),
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        last_seen_at=row["last_seen_at"],
        user_agent=str(row["user_agent"] or ""),
        ip_addr=str(row["ip_addr"] or ""),
        created_at=row["created_at"],
    )


class AuthStore:
    """PostgreSQL-backed store for user accounts and opaque session tokens."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @property
    def engine(self) -> AsyncEngine:
        """Expose the async SQLAlchemy engine for sibling read-only queries."""
        return self._engine

    async def has_any_users(self) -> bool:
        """Return True once at least one user exists in the store."""
        async with self._engine.connect() as conn:
            found = (await conn.execute(select(users.c.id).limit(1))).scalar_one_or_none()
        return found is not None

    async def reset_user_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        now: datetime | None = None,
    ) -> UserRecord:
        """Reset a user's password hash and immediately revoke all active sessions."""
        clean_uid = strip_required(user_id, "user_id")
        clean_hash = strip_required(password_hash, "password_hash")
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(password_hash=clean_hash, updated_at=ref_now)
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await conn.execute(
                update(user_sessions)
                .where(
                    and_(
                        user_sessions.c.user_id == clean_uid,
                        user_sessions.c.revoked_at.is_(None),
                    )
                )
                .values(revoked_at=ref_now)
            )
        return row_to_user(row)

    async def create_user(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        requested_dept: str = "",
        apply_reason: str = "",
        is_admin: bool = False,
        status: UserStatus = "active",
        approved_by: str | None = None,
        approved_at: datetime | None = None,
        user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        """Insert a new user record, failing closed on duplicate normalized email."""
        clean_email = normalize_email(email)
        clean_name = strip_required(display_name, "display_name")
        clean_hash = strip_required(password_hash, "password_hash")
        ref_now = now_utc(now)
        uid = user_id.strip() if user_id and user_id.strip() else str(uuid.uuid4())
        norm_approved_at = ensure_aware_datetime(approved_at) if approved_at is not None else None
        stmt = (
            insert(users)
            .values(
                id=uid,
                email=clean_email,
                display_name=clean_name,
                password_hash=clean_hash,
                dept_id=dept_id.strip(),
                requested_dept=requested_dept.strip(),
                apply_reason=apply_reason.strip(),
                is_admin=is_admin,
                status=status,
                approved_by=approved_by.strip() if approved_by and approved_by.strip() else None,
                approved_at=norm_approved_at,
                created_at=ref_now,
                updated_at=ref_now,
            )
            .returning(users)
        )
        try:
            async with self._engine.begin() as conn:
                row = (await conn.execute(stmt)).mappings().one()
        except IntegrityError as exc:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            ) from exc
        return row_to_user(row)

    async def get_user_by_id(self, user_id: str) -> UserRecord | None:
        clean_id = strip_required(user_id, "user_id")
        stmt = select(users).where(users.c.id == clean_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return row_to_user(row) if row is not None else None

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        try:
            clean_email = normalize_email(email)
        except ValueError:
            return None
        stmt = select(users).where(users.c.email == clean_email)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return row_to_user(row) if row is not None else None

    async def get_user_credentials_by_email(self, email: str) -> tuple[UserRecord, str] | None:
        try:
            clean_email = normalize_email(email)
        except ValueError:
            return None
        stmt = select(users).where(users.c.email == clean_email)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            return None
        return row_to_user(row), str(row["password_hash"])

    async def list_users(
        self,
        *,
        status: UserStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[UserRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        needle = search.strip().lower() if search and search.strip() else None
        conditions: list[Any] = []
        if status is not None:
            conditions.append(users.c.status == status)
        if needle is not None:
            like_pattern = f"%{needle}%"
            conditions.append(
                or_(
                    func.lower(users.c.email).like(like_pattern),
                    func.lower(users.c.display_name).like(like_pattern),
                    func.lower(users.c.dept_id).like(like_pattern),
                    func.lower(users.c.requested_dept).like(like_pattern),
                )
            )
        count_stmt = select(func.count()).select_from(users)
        data_stmt = (
            select(users)
            .order_by(users.c.created_at.desc(), users.c.id.asc())
            .limit(limit)
            .offset(offset)
        )
        if conditions:
            cond = and_(*conditions)
            count_stmt = count_stmt.where(cond)
            data_stmt = data_stmt.where(cond)
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [row_to_user(row) for row in rows], total

    async def update_user_status(
        self,
        user_id: str,
        *,
        status: UserStatus,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == clean_uid and status != "active":
            raise FailClosedError(
                "CANNOT_DISABLE_SELF",
                "Administrators cannot disable or reject their own active account.",
            )
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(status=status, updated_at=ref_now)
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if status in {"disabled", "rejected"}:
                await conn.execute(
                    update(user_sessions)
                    .where(
                        user_sessions.c.user_id == clean_uid,
                        user_sessions.c.revoked_at.is_(None),
                    )
                    .values(revoked_at=ref_now)
                )
        return row_to_user(row)

    async def create_session(
        self,
        user_id: str,
        *,
        ttl_hours: int = 168,
        user_agent: str = "",
        ip_addr: str = "",
        now: datetime | None = None,
    ) -> tuple[str, UserSessionRecord]:
        clean_uid = strip_required(user_id, "user_id")
        if ttl_hours < 1:
            raise ValueError("ttl_hours must be >= 1.")
        ref_now = now_utc(now)
        raw_token = generate_session_token()
        token_hash = hash_session_token(raw_token)
        stmt = (
            insert(user_sessions)
            .values(
                token_hash=token_hash,
                user_id=clean_uid,
                expires_at=ref_now + timedelta(hours=ttl_hours),
                revoked_at=None,
                last_seen_at=ref_now,
                user_agent=user_agent[:512],
                ip_addr=ip_addr[:128],
                created_at=ref_now,
            )
            .returning(user_sessions)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return raw_token, _row_to_session(row)

    async def get_session_user(
        self,
        raw_token: str,
        *,
        now: datetime | None = None,
        touch: bool = True,
    ) -> tuple[UserRecord, UserSessionRecord] | None:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return None
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(user_sessions).where(
                            user_sessions.c.token_hash == token_hash,
                            user_sessions.c.revoked_at.is_(None),
                            user_sessions.c.expires_at > ref_now,
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if sess_row is None:
                return None
            user_row = (
                (await conn.execute(select(users).where(users.c.id == str(sess_row["user_id"]))))
                .mappings()
                .one_or_none()
            )
            if user_row is None:
                return None
            if touch:
                sess_row = (
                    (
                        await conn.execute(
                            update(user_sessions)
                            .where(user_sessions.c.token_hash == token_hash)
                            .values(last_seen_at=ref_now)
                            .returning(user_sessions)
                        )
                    )
                    .mappings()
                    .one()
                )
        return row_to_user(user_row), _row_to_session(sess_row)

    async def revoke_session(self, raw_token: str, *, now: datetime | None = None) -> bool:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return False
        ref_now = now_utc(now)
        stmt = (
            update(user_sessions)
            .where(
                user_sessions.c.token_hash == token_hash,
                user_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=ref_now)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0) > 0

    async def revoke_user_sessions(self, user_id: str, *, now: datetime | None = None) -> int:
        clean_uid = strip_required(user_id, "user_id")
        ref_now = now_utc(now)
        stmt = (
            update(user_sessions)
            .where(
                user_sessions.c.user_id == clean_uid,
                user_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=ref_now)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0)


__all__ = [
    "AuthStore",
    "DemoAccountHint",
    "UserSessionRecord",
    "now_utc",
    "row_to_user",
    "strip_required",
    "validate_pagination",
]
