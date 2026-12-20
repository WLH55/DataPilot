"""RBAC table/column/PII policy models and Fail-Closed user RLS scope resolution."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from datapilot.core.errors import FailClosedError
from datapilot.core.security import FilterScalar, RowFilter, TableGrant, UserContext

type UserStatus = Literal["pending_approval", "active", "rejected", "disabled"]
type DepartmentMemberRole = Literal["owner", "admin", "member"]

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_TABLE_FQN_RE = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*){0,2}$")


def _ensure_aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _normalize_ident_tuple(values: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        ident = raw.strip().lower()
        if not ident:
            continue
        if not _IDENT_RE.fullmatch(ident):
            raise ValueError(f"Invalid SQL column identifier: {raw!r}")
        if ident not in seen:
            seen.add(ident)
            cleaned.append(ident)
    return tuple(cleaned)


def _normalize_table_fqn(value: str, *, allow_wildcard: bool = False) -> str:
    cleaned = value.strip().lower()
    if allow_wildcard and cleaned == "*":
        return "*"
    if not _TABLE_FQN_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid table identifier: {value!r}")
    return cleaned


def _dedupe_scalars(values: Sequence[FilterScalar]) -> tuple[FilterScalar, ...]:
    deduped = {(type(v).__name__, v): v for v in values}
    return tuple(deduped.values())


class UserRecord(BaseModel):
    """Public user account metadata (deliberately excludes password_hash)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    email: str
    display_name: str
    dept_id: str = ""
    requested_dept: str = ""
    apply_reason: str = ""
    is_admin: bool = False
    status: UserStatus = "pending_approval"
    approved_by: str | None = None
    approved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_required_ts(cls, value: datetime) -> datetime:
        return _ensure_aware_utc(value)

    @field_validator("approved_at")
    @classmethod
    def _normalize_optional_ts(cls, value: datetime | None) -> datetime | None:
        return _ensure_aware_utc(value) if value is not None else None


class RoleRecord(BaseModel):
    """RBAC role metadata governing table/column/PII policies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    role_key: str
    display_name: str
    description: str = ""
    dept_id: str | None = None
    is_system: bool = False
    created_at: datetime
    updated_at: datetime

    @field_validator("role_key")
    @classmethod
    def _normalize_role_key(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("role_key must be non-empty.")
        return cleaned

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_ts(cls, value: datetime) -> datetime:
        return _ensure_aware_utc(value)


class RoleTableGrantRecord(BaseModel):
    """Role-level table, allowed column, PII column, and RLS requirement policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    role_id: str = ""
    table_fqn: str
    allowed_columns: tuple[str, ...] = ()
    pii_columns: tuple[str, ...] = ()
    required_rls_columns: tuple[str, ...] = ()
    fixed_row_filters: tuple[RowFilter, ...] = ()
    allow_all_rows: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("table_fqn")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        return _normalize_table_fqn(value, allow_wildcard=False)

    @field_validator("allowed_columns", "pii_columns", "required_rls_columns", mode="before")
    @classmethod
    def _validate_columns(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        return _normalize_ident_tuple(value)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_ts(cls, value: datetime | None) -> datetime | None:
        return _ensure_aware_utc(value) if value is not None else None


class DepartmentTableGrantRecord(BaseModel):
    """Platform-assigned table/column/PII ceiling governing one department."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    dept_id: str = ""
    table_fqn: str
    allowed_columns: tuple[str, ...] = ()
    pii_columns: tuple[str, ...] = ()
    allow_all_columns: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("table_fqn")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        return _normalize_table_fqn(value, allow_wildcard=False)

    @field_validator("allowed_columns", "pii_columns", mode="before")
    @classmethod
    def _validate_columns(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        return _normalize_ident_tuple(value)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_ts(cls, value: datetime | None) -> datetime | None:
        return _ensure_aware_utc(value) if value is not None else None


def enforce_department_table_ceiling(
    grants: Sequence[RoleTableGrantRecord],
    ceilings: Sequence[DepartmentTableGrantRecord],
    *,
    semantic_column_policies: Mapping[str, tuple[frozenset[str], frozenset[str]]] | None = None,
) -> tuple[RoleTableGrantRecord, ...]:
    """Validate that department-scoped role grants stay within department ceilings and merge PII."""
    ceiling_map = {item.table_fqn: item for item in ceilings}
    sem_policies = semantic_column_policies or {}
    normalized: list[RoleTableGrantRecord] = []
    for grant in grants:
        ceiling = ceiling_map.get(grant.table_fqn)
        if ceiling is None:
            raise FailClosedError(
                "DEPARTMENT_CEILING_EXCEEDED",
                f"Table '{grant.table_fqn}' is not granted in this department's table ceiling.",
            )
        sem_forbidden, sem_pii = sem_policies.get(grant.table_fqn, (frozenset(), frozenset()))
        forbidden_hit = sorted(set(grant.allowed_columns) & sem_forbidden)
        if forbidden_hit:
            raise FailClosedError(
                "FORBIDDEN_COLUMN_NOT_ALLOWED",
                f"Forbidden columns {forbidden_hit} on '{grant.table_fqn}' cannot be granted.",
            )
        if not ceiling.allow_all_columns:
            allowed_set = set(ceiling.allowed_columns)
            disallowed = sorted(set(grant.allowed_columns) - allowed_set)
            if disallowed:
                raise FailClosedError(
                    "DEPARTMENT_CEILING_EXCEEDED",
                    f"Columns {disallowed} on '{grant.table_fqn}' exceed the department ceiling.",
                )
        merged_pii = tuple(sorted(set(grant.pii_columns) | set(ceiling.pii_columns) | sem_pii))
        normalized.append(grant.model_copy(update={"pii_columns": merged_pii}))
    return tuple(normalized)


class RlsScopeInput(BaseModel):
    """Validated admin input for configuring a user-level RLS row filter scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_fqn: str = "*"
    column_name: str
    op: Literal["eq", "in"] = "eq"
    values: tuple[FilterScalar, ...] = ()
    allow_all_rows: bool = False

    @field_validator("table_fqn")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        return _normalize_table_fqn(value, allow_wildcard=True)

    @field_validator("column_name")
    @classmethod
    def _normalize_column(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned == "*":
            return "*"
        if not _IDENT_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid RLS column identifier: {value!r}")
        return cleaned

    @model_validator(mode="after")
    def _validate_scope_consistency(self) -> RlsScopeInput:
        if self.allow_all_rows:
            return self
        if self.column_name == "*":
            raise ValueError("column_name='*' is only permitted when allow_all_rows=True.")
        rf = RowFilter(column=self.column_name, op=self.op, values=self.values)
        object.__setattr__(self, "values", rf.values)
        return self


class UserRlsScopeRecord(BaseModel):
    """Persisted user-level RLS scope row from PostgreSQL user_rls_scopes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    user_id: str
    table_fqn: str = "*"
    column_name: str
    op: Literal["eq", "in"] = "eq"
    values: tuple[FilterScalar, ...] = ()
    allow_all_rows: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("table_fqn")
    @classmethod
    def _validate_table(cls, value: str) -> str:
        return _normalize_table_fqn(value, allow_wildcard=True)

    @field_validator("column_name")
    @classmethod
    def _normalize_column(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned == "*":
            return "*"
        if not _IDENT_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid RLS column identifier: {value!r}")
        return cleaned

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_ts(cls, value: datetime | None) -> datetime | None:
        return _ensure_aware_utc(value) if value is not None else None


class RowFilterSummary(BaseModel):
    """Frontend-friendly summary of one active RLS RowFilter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    column: str
    op: Literal["eq", "in"]
    values: tuple[FilterScalar, ...]


class TableGrantSummary(BaseModel):
    """Frontend-friendly summary of one resolved TableGrant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_fqn: str
    allowed_columns: tuple[str, ...]
    pii_columns: tuple[str, ...] = ()
    row_filters: tuple[RowFilterSummary, ...] = ()


def _scope_to_row_filter(scope: UserRlsScopeRecord) -> RowFilter | None:
    """Convert a persisted user RLS scope to a valid RowFilter, or None if invalid/empty."""
    if scope.allow_all_rows or scope.column_name == "*" or not scope.values:
        return None
    if scope.op == "eq":
        if len(scope.values) != 1:
            return None
        return RowFilter(column=scope.column_name, op="eq", values=(scope.values[0],))
    return RowFilter(column=scope.column_name, op="in", values=scope.values)


def _merge_fixed_filters(grants: Sequence[RoleTableGrantRecord]) -> dict[str, RowFilter]:
    """Merge role-level fixed_row_filters per column across multiple roles."""
    values_by_col: dict[str, list[FilterScalar]] = {}
    ops_by_col: dict[str, set[Literal["eq", "in"]]] = {}
    for grant in grants:
        for rf in grant.fixed_row_filters:
            values_by_col.setdefault(rf.column, []).extend(rf.values)
            ops_by_col.setdefault(rf.column, set()).add(rf.op)
    merged: dict[str, RowFilter] = {}
    for col, raw_values in values_by_col.items():
        unique = _dedupe_scalars(raw_values)
        if not unique:
            continue
        if len(unique) == 1 and "in" not in ops_by_col[col]:
            merged[col] = RowFilter(column=col, op="eq", values=unique)
        else:
            merged[col] = RowFilter(column=col, op="in", values=unique)
    return merged


def _clip_grant_to_ceiling(
    grant: RoleTableGrantRecord,
    ceiling: DepartmentTableGrantRecord | None,
) -> RoleTableGrantRecord | None:
    if ceiling is None:
        return None
    if ceiling.allow_all_columns:
        allowed = grant.allowed_columns
    else:
        ceiling_cols = set(ceiling.allowed_columns)
        allowed = tuple(col for col in grant.allowed_columns if col in ceiling_cols)
    if not allowed:
        return None
    merged_pii = tuple(sorted(set(grant.pii_columns) | set(ceiling.pii_columns)))
    return grant.model_copy(update={"allowed_columns": allowed, "pii_columns": merged_pii})


def _intersect_row_filters(left: RowFilter, right: RowFilter) -> RowFilter | None:
    """Intersect two RowFilters on the same column; return None when intersection is empty."""
    right_vals = set(right.values)
    common = tuple(v for v in left.values if v in right_vals)
    if not common:
        return None
    op: Literal["eq", "in"] = (
        "eq" if len(common) == 1 and left.op == "eq" and right.op == "eq" else "in"
    )
    return RowFilter(column=left.column, op=op, values=common)


def resolve_user_context(
    user: UserRecord,
    roles: Sequence[RoleRecord],
    role_grants: Sequence[RoleTableGrantRecord],
    user_scopes: Sequence[UserRlsScopeRecord],
    *,
    dept_ceilings: Sequence[DepartmentTableGrantRecord] | None = None,
    semantic_column_policies: Mapping[str, tuple[frozenset[str], frozenset[str]]] | None = None,
) -> UserContext:
    """Resolve a fresh Fail-Closed UserContext from roles, ceilings, grants, and user RLS scopes."""
    effective_dept = user.dept_id.strip() or "unassigned"
    if user.status != "active" or not roles:
        return UserContext(
            user_id=user.id,
            dept_id=effective_dept,
            roles=frozenset(),
            table_grants={},
        )

    active_roles: list[RoleRecord] = []
    dept_scoped_role_ids: set[str] = set()
    for role in roles:
        if role.dept_id is not None and role.dept_id.strip():
            if not user.dept_id.strip() or role.dept_id.strip() != user.dept_id.strip():
                continue
            if role.id:
                dept_scoped_role_ids.add(role.id)
        active_roles.append(role)

    if not active_roles:
        return UserContext(
            user_id=user.id,
            dept_id=effective_dept,
            roles=frozenset(),
            table_grants={},
        )

    role_ids = {role.id for role in active_roles if role.id}
    role_keys = frozenset(role.role_key for role in active_roles if role.role_key)
    owned_scopes = [scope for scope in user_scopes if scope.user_id == user.id]
    ceiling_by_table: dict[str, DepartmentTableGrantRecord] = {
        c.table_fqn: c for c in (dept_ceilings or ())
    }
    sem_policies = semantic_column_policies or {}

    grants_by_table: dict[str, list[RoleTableGrantRecord]] = {}
    for grant in role_grants:
        if role_ids and grant.role_id and grant.role_id not in role_ids:
            continue
        effective_grant: RoleTableGrantRecord | None = grant
        if grant.role_id in dept_scoped_role_ids and not user.is_admin:
            effective_grant = _clip_grant_to_ceiling(grant, ceiling_by_table.get(grant.table_fqn))
        if effective_grant is None:
            continue
        grants_by_table.setdefault(effective_grant.table_fqn, []).append(effective_grant)

    wildcard_scopes = [scope for scope in owned_scopes if scope.table_fqn == "*"]
    wildcard_allow_all = any(scope.allow_all_rows for scope in wildcard_scopes)
    wildcard_by_col: dict[str, UserRlsScopeRecord] = {
        scope.column_name: scope for scope in wildcard_scopes if scope.column_name != "*"
    }

    resolved_grants: dict[str, TableGrant] = {}
    for tbl, grants in sorted(grants_by_table.items()):
        sem_forbidden, sem_pii = sem_policies.get(tbl, (frozenset(), frozenset()))
        allowed_cols = (
            frozenset(col for grant in grants for col in grant.allowed_columns) - sem_forbidden
        )
        if not allowed_cols:
            continue
        pii_cols = frozenset(col for grant in grants for col in grant.pii_columns) | sem_pii

        platform_grants = [g for g in grants if g.role_id not in dept_scoped_role_ids]
        dept_grants = [g for g in grants if g.role_id in dept_scoped_role_ids]
        # Department roles MUST NEVER relax row restrictions imposed by platform-global roles.
        grant_allow_all = (
            any(g.allow_all_rows for g in platform_grants)
            if platform_grants
            else any(g.allow_all_rows for g in dept_grants)
        )
        table_scopes = [scope for scope in owned_scopes if scope.table_fqn == tbl]
        table_allow_all = any(scope.allow_all_rows for scope in table_scopes)
        allow_all_rows = grant_allow_all or wildcard_allow_all or table_allow_all

        if allow_all_rows:
            resolved_grants[tbl] = TableGrant(
                allowed_columns=allowed_cols,
                pii_columns=pii_cols,
                row_filters=(),
            )
            continue

        table_by_col: dict[str, UserRlsScopeRecord] = {
            scope.column_name: scope for scope in table_scopes if scope.column_name != "*"
        }
        # Merge fixed filters: platform fixed filters cannot be widened by department roles.
        fixed_by_col = _merge_fixed_filters(platform_grants) if platform_grants else {}
        dept_fixed = _merge_fixed_filters(dept_grants) if dept_grants else {}
        conflict_empty = False
        for col, drf in dept_fixed.items():
            if col in fixed_by_col:
                inter = _intersect_row_filters(fixed_by_col[col], drf)
                if inter is None:
                    conflict_empty = True
                    break
                fixed_by_col[col] = inter
            else:
                fixed_by_col[col] = drf
        if conflict_empty:
            continue
        required_cols = frozenset(col for grant in grants for col in grant.required_rls_columns)

        # Table-specific user scope overrides wildcard scope for the same column.
        effective_user_filters: dict[str, RowFilter | None] = {}
        for col, scope in wildcard_by_col.items():
            effective_user_filters[col] = _scope_to_row_filter(scope)
        for col, scope in table_by_col.items():
            effective_user_filters[col] = _scope_to_row_filter(scope)

        final_filters: dict[str, RowFilter] = dict(fixed_by_col)
        for col, maybe_rf in effective_user_filters.items():
            if col in required_cols or col in allowed_cols:
                if maybe_rf is not None:
                    if col in fixed_by_col:
                        inter = _intersect_row_filters(fixed_by_col[col], maybe_rf)
                        if inter is None:
                            conflict_empty = True
                            break
                        final_filters[col] = inter
                    else:
                        final_filters[col] = maybe_rf
                elif col in table_by_col:
                    # Explicit invalid/empty table-specific override must fail closed.
                    final_filters.pop(col, None)
        if conflict_empty:
            continue

        if any(req_col not in final_filters for req_col in required_cols):
            continue

        ordered_filters = tuple(final_filters[col] for col in sorted(final_filters))
        resolved_grants[tbl] = TableGrant(
            allowed_columns=allowed_cols,
            pii_columns=pii_cols,
            row_filters=ordered_filters,
        )

    return UserContext(
        user_id=user.id,
        dept_id=effective_dept,
        roles=role_keys,
        table_grants=resolved_grants,
    )


def summarize_table_grants(ctx: UserContext) -> list[TableGrantSummary]:
    """Convert a resolved UserContext into sorted, UI-friendly TableGrantSummary items."""
    summaries: list[TableGrantSummary] = []
    for table_fqn, grant in sorted(ctx.table_grants.items()):
        summaries.append(
            TableGrantSummary(
                table_fqn=table_fqn,
                allowed_columns=tuple(sorted(grant.allowed_columns)),
                pii_columns=tuple(sorted(grant.pii_columns)),
                row_filters=tuple(
                    RowFilterSummary(column=rf.column, op=rf.op, values=rf.values)
                    for rf in sorted(grant.row_filters, key=lambda item: item.column)
                ),
            )
        )
    return summaries


__all__ = [
    "DepartmentMemberRole",
    "DepartmentTableGrantRecord",
    "RlsScopeInput",
    "RoleRecord",
    "RoleTableGrantRecord",
    "RowFilterSummary",
    "TableGrantSummary",
    "UserRecord",
    "UserRlsScopeRecord",
    "UserStatus",
    "enforce_department_table_ceiling",
    "resolve_user_context",
    "summarize_table_grants",
]
