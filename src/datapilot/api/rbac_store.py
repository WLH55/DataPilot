"""PostgreSQL 17 (SQLAlchemy 2.0 Core) repository for roles, table grants, and RLS scopes."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.api.auth import normalize_email
from datapilot.api.auth_store import now_utc, row_to_user, strip_required
from datapilot.api.rbac import (
    RlsScopeInput,
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    resolve_user_context,
)
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter, UserContext
from datapilot.db.tables import (
    role_table_grants,
    roles,
    semantic_columns,
    semantic_tables,
    user_rls_scopes,
    user_roles,
    users,
)


class RoleWithGrants(BaseModel):
    """RBAC role bundled with its table/column/PII grants."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: RoleRecord
    table_grants: tuple[RoleTableGrantRecord, ...] = ()


def check_unique_scopes(scopes: Sequence[RlsScopeInput]) -> None:
    """Reject duplicate (table_fqn, column_name) RLS scope entries."""
    seen: set[tuple[str, str]] = set()
    for scope in scopes:
        key = (scope.table_fqn, scope.column_name)
        if key in seen:
            raise RecoverableToolError(
                "DUPLICATE_RLS_SCOPE",
                f"Duplicate RLS scope for table '{scope.table_fqn}', column '{scope.column_name}'.",
            )
        seen.add(key)


def _row_to_role(row: Mapping[Any, Any]) -> RoleRecord:
    return RoleRecord(
        id=str(row["id"]),
        role_key=str(row["role_key"]),
        display_name=str(row["display_name"]),
        description=str(row["description"] or ""),
        is_system=bool(row["is_system"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_role_grant(row: Mapping[Any, Any]) -> RoleTableGrantRecord:
    raw_fixed = row["fixed_row_filters"] or ()
    fixed = tuple(RowFilter.model_validate(item) for item in raw_fixed)
    return RoleTableGrantRecord(
        id=str(row["id"]),
        role_id=str(row["role_id"]),
        table_fqn=str(row["table_fqn"]),
        allowed_columns=tuple(str(c) for c in (row["allowed_columns"] or ())),
        pii_columns=tuple(str(c) for c in (row["pii_columns"] or ())),
        required_rls_columns=tuple(str(c) for c in (row["required_rls_columns"] or ())),
        fixed_row_filters=fixed,
        allow_all_rows=bool(row["allow_all_rows"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_rls_scope(row: Mapping[Any, Any]) -> UserRlsScopeRecord:
    return UserRlsScopeRecord(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        table_fqn=str(row["table_fqn"]),
        column_name=str(row["column_name"]),
        op=row["op"],
        values=tuple(row["values_json"] or ()),
        allow_all_rows=bool(row["allow_all_rows"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def _insert_role_grants(
    conn: AsyncConnection,
    role_id: str,
    table_grants: Sequence[RoleTableGrantRecord],
    ref_now: datetime,
) -> None:
    deduped: dict[str, RoleTableGrantRecord] = {g.table_fqn: g for g in table_grants}
    for tbl_fqn in sorted(deduped):
        grant = deduped[tbl_fqn]
        await conn.execute(
            insert(role_table_grants).values(
                id=grant.id or str(uuid.uuid4()),
                role_id=role_id,
                table_fqn=grant.table_fqn,
                allowed_columns=list(grant.allowed_columns),
                pii_columns=list(grant.pii_columns),
                required_rls_columns=list(grant.required_rls_columns),
                fixed_row_filters=[rf.model_dump(mode="json") for rf in grant.fixed_row_filters],
                allow_all_rows=grant.allow_all_rows,
                created_at=ref_now,
                updated_at=ref_now,
            )
        )


async def _fetch_role_grants(
    conn: AsyncConnection, role_id: str
) -> tuple[RoleTableGrantRecord, ...]:
    rows = (
        (
            await conn.execute(
                select(role_table_grants)
                .where(role_table_grants.c.role_id == role_id)
                .order_by(role_table_grants.c.table_fqn.asc())
            )
        )
        .mappings()
        .all()
    )
    return tuple(_row_to_role_grant(r) for r in rows)


async def _replace_user_roles_pg(
    conn: AsyncConnection,
    user_id: str,
    role_ids: Sequence[str],
    ref_now: datetime,
) -> None:
    unique_ids = list(dict.fromkeys(rid.strip() for rid in role_ids if rid.strip()))
    if unique_ids:
        found = set(
            (await conn.execute(select(roles.c.id).where(roles.c.id.in_(unique_ids)))).scalars()
        )
        missing = [rid for rid in unique_ids if rid not in found]
        if missing:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Unknown role IDs: {missing}")
    await conn.execute(delete(user_roles).where(user_roles.c.user_id == user_id))
    for rid in unique_ids:
        await conn.execute(
            insert(user_roles).values(user_id=user_id, role_id=rid, assigned_at=ref_now)
        )


async def _replace_user_scopes_pg(
    conn: AsyncConnection,
    user_id: str,
    scopes: Sequence[RlsScopeInput],
    ref_now: datetime,
) -> None:
    check_unique_scopes(scopes)
    await conn.execute(delete(user_rls_scopes).where(user_rls_scopes.c.user_id == user_id))
    for scope in scopes:
        await conn.execute(
            insert(user_rls_scopes).values(
                id=str(uuid.uuid4()),
                user_id=user_id,
                table_fqn=scope.table_fqn,
                column_name=scope.column_name,
                op=scope.op,
                values_json=list(scope.values),
                allow_all_rows=scope.allow_all_rows,
                created_at=ref_now,
                updated_at=ref_now,
            )
        )


async def _query_semantic_column_policies(
    conn: AsyncConnection, table_fqns: Collection[str]
) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    normalized = sorted({t.strip().lower() for t in table_fqns if t and t.strip()})
    if not normalized:
        return {}
    stmt = (
        select(
            func.lower(semantic_tables.c.table_fqn).label("table_fqn"),
            func.lower(semantic_columns.c.column_name).label("column_name"),
            semantic_columns.c.is_forbidden,
            semantic_columns.c.is_pii,
        )
        .join(semantic_tables, semantic_columns.c.table_id == semantic_tables.c.id)
        .where(
            and_(
                func.lower(semantic_tables.c.table_fqn).in_(normalized),
                or_(
                    semantic_columns.c.is_forbidden.is_(True),
                    semantic_columns.c.is_pii.is_(True),
                ),
            )
        )
    )
    rows = (await conn.execute(stmt)).mappings().all()
    forb_by_tbl: dict[str, set[str]] = {}
    pii_by_tbl: dict[str, set[str]] = {}
    for row in rows:
        tbl = str(row["table_fqn"])
        col = str(row["column_name"])
        if bool(row["is_forbidden"]):
            forb_by_tbl.setdefault(tbl, set()).add(col)
        if bool(row["is_pii"]):
            pii_by_tbl.setdefault(tbl, set()).add(col)
    return {
        tbl: (
            frozenset(forb_by_tbl.get(tbl, ())),
            frozenset(pii_by_tbl.get(tbl, ())),
        )
        for tbl in set(forb_by_tbl) | set(pii_by_tbl)
    }


class RbacStore:
    """PostgreSQL-backed repository for RBAC roles, table grants, RLS scopes, and UserContext."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def upsert_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        role_id: str | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        clean_key = strip_required(role_key, "role_key").lower()
        clean_name = strip_required(display_name, "display_name")
        ref_now = now_utc(now)
        rid = role_id.strip() if role_id and role_id.strip() else str(uuid.uuid4())
        async with self._engine.begin() as conn:
            role_stmt = (
                pg_insert(roles)
                .values(
                    id=rid,
                    role_key=clean_key,
                    display_name=clean_name,
                    description=description.strip(),
                    is_system=is_system,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
                .on_conflict_do_update(
                    index_elements=[roles.c.role_key],
                    set_={
                        "display_name": clean_name,
                        "description": description.strip(),
                        "is_system": is_system,
                        "updated_at": ref_now,
                    },
                )
                .returning(roles)
            )
            resolved_role = _row_to_role((await conn.execute(role_stmt)).mappings().one())
            if table_grants is not None:
                await conn.execute(
                    delete(role_table_grants).where(role_table_grants.c.role_id == resolved_role.id)
                )
                await _insert_role_grants(conn, resolved_role.id, table_grants, ref_now)
            grants = await _fetch_role_grants(conn, resolved_role.id)
        return RoleWithGrants(role=resolved_role, table_grants=grants)

    async def create_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        """Atomically insert a new role (failing closed with ROLE_KEY_EXISTS on conflict)."""
        clean_key = strip_required(role_key, "role_key").lower()
        clean_name = strip_required(display_name, "display_name")
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            try:
                role_row = (
                    (
                        await conn.execute(
                            insert(roles)
                            .values(
                                id=str(uuid.uuid4()),
                                role_key=clean_key,
                                display_name=clean_name,
                                description=description.strip(),
                                is_system=is_system,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(roles)
                        )
                    )
                    .mappings()
                    .one()
                )
            except IntegrityError as exc:
                raise FailClosedError(
                    "ROLE_KEY_EXISTS", f"Role key '{clean_key}' already exists."
                ) from exc
            resolved_role = _row_to_role(role_row)
            if table_grants is not None:
                await _insert_role_grants(conn, resolved_role.id, table_grants, ref_now)
            grants = await _fetch_role_grants(conn, resolved_role.id)
        return RoleWithGrants(role=resolved_role, table_grants=grants)

    async def create_user_with_access(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        is_admin: bool = False,
        approved_by: str = "",
        role_ids: Sequence[str] = (),
        rls_scopes: Sequence[RlsScopeInput] = (),
        now: datetime | None = None,
    ) -> UserRecord:
        """Atomically create an active user with initial roles and RLS scopes in one transaction."""
        clean_email = normalize_email(email)
        clean_name = strip_required(display_name, "display_name")
        clean_hash = strip_required(password_hash, "password_hash")
        clean_dept = dept_id.strip().lower()
        ref_now = now_utc(now)
        uid = str(uuid.uuid4())
        async with self._engine.begin() as conn:
            try:
                user_row = (
                    (
                        await conn.execute(
                            insert(users)
                            .values(
                                id=uid,
                                email=clean_email,
                                display_name=clean_name,
                                password_hash=clean_hash,
                                dept_id=clean_dept,
                                requested_dept=clean_dept,
                                apply_reason="",
                                is_admin=is_admin,
                                status="active",
                                approved_by=approved_by.strip() or None,
                                approved_at=ref_now,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(users)
                        )
                    )
                    .mappings()
                    .one()
                )
            except IntegrityError as exc:
                raise FailClosedError(
                    "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
                ) from exc
            if role_ids:
                await _replace_user_roles_pg(conn, uid, role_ids, ref_now)
            if rls_scopes:
                await _replace_user_scopes_pg(conn, uid, rls_scopes, ref_now)
        return row_to_user(user_row)

    async def update_user_permissions(
        self,
        user_id: str,
        *,
        dept_id: str | None = None,
        role_ids: Sequence[str] | None = None,
        rls_scopes: Sequence[RlsScopeInput] | None = None,
        is_admin: bool | None = None,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == clean_uid and is_admin is False:
            raise FailClosedError(
                "CANNOT_REMOVE_OWN_ADMIN",
                "Administrators cannot revoke their own admin privileges.",
            )
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            existing_row = (
                (await conn.execute(select(users).where(users.c.id == clean_uid).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if existing_row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if role_ids is not None:
                await _replace_user_roles_pg(conn, clean_uid, role_ids, ref_now)
            if rls_scopes is not None:
                await _replace_user_scopes_pg(conn, clean_uid, rls_scopes, ref_now)
            values: dict[str, Any] = {"updated_at": ref_now}
            if dept_id is not None:
                values["dept_id"] = dept_id.strip()
            if is_admin is not None:
                values["is_admin"] = is_admin
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(**values)
                        .returning(users)
                    )
                )
                .mappings()
                .one()
            )
        return row_to_user(row)

    async def update_role_by_id(
        self,
        role_id: str,
        *,
        display_name: str,
        description: str = "",
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        """Atomically update an existing role's display metadata and table grants by role ID."""
        clean_id = strip_required(role_id, "role_id")
        clean_name = strip_required(display_name, "display_name")
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            role_row = (
                (
                    await conn.execute(
                        update(roles)
                        .where(roles.c.id == clean_id)
                        .values(
                            display_name=clean_name,
                            description=description.strip(),
                            updated_at=ref_now,
                        )
                        .returning(roles)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
            resolved_role = _row_to_role(role_row)
            if table_grants is not None:
                await conn.execute(
                    delete(role_table_grants).where(role_table_grants.c.role_id == resolved_role.id)
                )
                await _insert_role_grants(conn, resolved_role.id, table_grants, ref_now)
            grants = await _fetch_role_grants(conn, resolved_role.id)
        return RoleWithGrants(role=resolved_role, table_grants=grants)

    async def delete_role(self, role_id: str) -> None:
        """Atomically delete a non-system role and cascade-clean its grants and user bindings."""
        clean_id = strip_required(role_id, "role_id")
        async with self._engine.begin() as conn:
            role_row = (
                (
                    await conn.execute(
                        select(roles.c.id, roles.c.role_key, roles.c.is_system)
                        .where(roles.c.id == clean_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
            if bool(role_row["is_system"]):
                raise FailClosedError(
                    "SYSTEM_ROLE_PROTECTED",
                    f"System role '{role_row['role_key']}' cannot be deleted.",
                )
            await conn.execute(
                delete(roles).where(roles.c.id == clean_id, roles.c.is_system.is_(False))
            )

    async def get_role_by_key(self, role_key: str) -> RoleWithGrants | None:
        clean_key = strip_required(role_key, "role_key").lower()
        async with self._engine.connect() as conn:
            role_row = (
                (await conn.execute(select(roles).where(roles.c.role_key == clean_key)))
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                return None
            resolved_role = _row_to_role(role_row)
            grants = await _fetch_role_grants(conn, resolved_role.id)
        return RoleWithGrants(role=resolved_role, table_grants=grants)

    async def get_role_by_id(self, role_id: str) -> RoleWithGrants | None:
        clean_id = strip_required(role_id, "role_id")
        async with self._engine.connect() as conn:
            role_row = (
                (await conn.execute(select(roles).where(roles.c.id == clean_id)))
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                return None
            resolved_role = _row_to_role(role_row)
            grants = await _fetch_role_grants(conn, resolved_role.id)
        return RoleWithGrants(role=resolved_role, table_grants=grants)

    async def list_roles(self) -> list[RoleWithGrants]:
        role_stmt = select(roles).order_by(roles.c.role_key.asc())
        async with self._engine.connect() as conn:
            role_rows = (await conn.execute(role_stmt)).mappings().all()
            role_ids = [str(r["id"]) for r in role_rows]
            grant_rows = (
                (
                    await conn.execute(
                        select(role_table_grants)
                        .where(role_table_grants.c.role_id.in_(role_ids))
                        .order_by(role_table_grants.c.table_fqn.asc())
                    )
                )
                .mappings()
                .all()
                if role_ids
                else []
            )
        grants_by_role: dict[str, list[RoleTableGrantRecord]] = {}
        for row in grant_rows:
            grant = _row_to_role_grant(row)
            grants_by_role.setdefault(grant.role_id, []).append(grant)
        return [
            RoleWithGrants(
                role=_row_to_role(row),
                table_grants=tuple(grants_by_role.get(str(row["id"]), ())),
            )
            for row in role_rows
        ]

    async def get_user_roles(self, user_id: str) -> list[RoleRecord]:
        clean_uid = strip_required(user_id, "user_id")
        stmt = (
            select(roles)
            .join(user_roles, roles.c.id == user_roles.c.role_id)
            .where(user_roles.c.user_id == clean_uid)
            .order_by(roles.c.role_key.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_role(row) for row in rows]

    async def get_user_rls_scopes(self, user_id: str) -> list[UserRlsScopeRecord]:
        clean_uid = strip_required(user_id, "user_id")
        stmt = (
            select(user_rls_scopes)
            .where(user_rls_scopes.c.user_id == clean_uid)
            .order_by(user_rls_scopes.c.table_fqn.asc(), user_rls_scopes.c.column_name.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_rls_scope(row) for row in rows]

    async def get_users_access_batch(
        self, user_ids: Sequence[str]
    ) -> tuple[dict[str, list[RoleRecord]], dict[str, list[UserRlsScopeRecord]]]:
        """Batch-load roles and RLS scopes for a page of users to avoid N+1 queries."""
        clean_ids = [uid.strip() for uid in user_ids if uid.strip()]
        roles_by_user: dict[str, list[RoleRecord]] = {uid: [] for uid in clean_ids}
        scopes_by_user: dict[str, list[UserRlsScopeRecord]] = {uid: [] for uid in clean_ids}
        if not clean_ids:
            return roles_by_user, scopes_by_user
        roles_stmt = (
            select(user_roles.c.user_id, roles)
            .join(roles, roles.c.id == user_roles.c.role_id)
            .where(user_roles.c.user_id.in_(clean_ids))
            .order_by(user_roles.c.user_id.asc(), roles.c.role_key.asc())
        )
        scopes_stmt = (
            select(user_rls_scopes)
            .where(user_rls_scopes.c.user_id.in_(clean_ids))
            .order_by(
                user_rls_scopes.c.user_id.asc(),
                user_rls_scopes.c.table_fqn.asc(),
                user_rls_scopes.c.column_name.asc(),
            )
        )
        async with self._engine.connect() as conn:
            role_rows = (await conn.execute(roles_stmt)).mappings().all()
            scope_rows = (await conn.execute(scopes_stmt)).mappings().all()
        for row in role_rows:
            roles_by_user.setdefault(str(row["user_id"]), []).append(_row_to_role(row))
        for row in scope_rows:
            scopes_by_user.setdefault(str(row["user_id"]), []).append(_row_to_rls_scope(row))
        return roles_by_user, scopes_by_user

    async def set_user_roles(
        self,
        user_id: str,
        role_ids: Sequence[str],
        *,
        now: datetime | None = None,
    ) -> list[RoleRecord]:
        clean_uid = strip_required(user_id, "user_id")
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await _replace_user_roles_pg(conn, clean_uid, role_ids, ref_now)
        return await self.get_user_roles(clean_uid)

    async def set_user_rls_scopes(
        self,
        user_id: str,
        scopes: Sequence[RlsScopeInput],
        *,
        now: datetime | None = None,
    ) -> list[UserRlsScopeRecord]:
        clean_uid = strip_required(user_id, "user_id")
        ref_now = now_utc(now)
        async with self._engine.begin() as conn:
            exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await _replace_user_scopes_pg(conn, clean_uid, scopes, ref_now)
        return await self.get_user_rls_scopes(clean_uid)

    async def get_semantic_column_policies(
        self, table_fqns: Collection[str]
    ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        """Fetch (forbidden_columns, pii_columns) per table_fqn from semantic_columns."""
        async with self._engine.connect() as conn:
            return await _query_semantic_column_policies(conn, table_fqns)

    async def get_user_access_bundle(
        self, user_or_id: UserRecord | str
    ) -> tuple[UserRecord, list[RoleRecord], list[UserRlsScopeRecord], UserContext]:
        async with self._engine.connect() as conn:
            if isinstance(user_or_id, UserRecord):
                user = user_or_id
            else:
                clean_id = strip_required(user_or_id, "user_id")
                user_row = (
                    (await conn.execute(select(users).where(users.c.id == clean_id)))
                    .mappings()
                    .one_or_none()
                )
                if user_row is None:
                    raise RecoverableToolError(
                        "USER_NOT_FOUND", f"User '{user_or_id}' does not exist."
                    )
                user = row_to_user(user_row)
            role_rows = (
                (
                    await conn.execute(
                        select(roles)
                        .join(user_roles, roles.c.id == user_roles.c.role_id)
                        .where(user_roles.c.user_id == user.id)
                        .order_by(roles.c.role_key.asc())
                    )
                )
                .mappings()
                .all()
            )
            user_roles_list = [_row_to_role(r) for r in role_rows]
            role_ids = [r.id for r in user_roles_list]
            role_grants_list = (
                [
                    _row_to_role_grant(r)
                    for r in (
                        await conn.execute(
                            select(role_table_grants)
                            .where(role_table_grants.c.role_id.in_(role_ids))
                            .order_by(role_table_grants.c.table_fqn.asc())
                        )
                    )
                    .mappings()
                    .all()
                ]
                if role_ids
                else []
            )
            scope_rows = (
                (
                    await conn.execute(
                        select(user_rls_scopes)
                        .where(user_rls_scopes.c.user_id == user.id)
                        .order_by(
                            user_rls_scopes.c.table_fqn.asc(),
                            user_rls_scopes.c.column_name.asc(),
                        )
                    )
                )
                .mappings()
                .all()
            )
            scopes_list = [_row_to_rls_scope(r) for r in scope_rows]
            granted_tables = sorted({g.table_fqn for g in role_grants_list})
            sem_policies = await _query_semantic_column_policies(conn, granted_tables)
        ctx = resolve_user_context(
            user,
            user_roles_list,
            role_grants_list,
            scopes_list,
            semantic_column_policies=sem_policies,
        )
        return user, user_roles_list, scopes_list, ctx

    async def resolve_user_context_for_user(self, user_or_id: UserRecord | str) -> UserContext:
        _, _, _, ctx = await self.get_user_access_bundle(user_or_id)
        return ctx


__all__ = [
    "RbacStore",
    "RoleWithGrants",
    "check_unique_scopes",
]
