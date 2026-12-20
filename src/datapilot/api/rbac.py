"""RBAC table/column/PII policy models and Fail-Closed user RLS scope resolution."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from datapilot.core.security import FilterScalar, RowFilter, TableGrant, UserContext

type UserStatus = Literal["pending_approval", "active", "rejected", "disabled"]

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
    status: UserStatus = "active"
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
    semantic_column_policies: Mapping[str, tuple[frozenset[str], frozenset[str]]] | None = None,
) -> UserContext:
    """Resolve a fresh Fail-Closed UserContext from role unions and user RLS scopes."""
    effective_dept = user.dept_id.strip() or "unassigned"
    if user.status != "active" or not roles:
        return UserContext(
            user_id=user.id,
            dept_id=effective_dept,
            roles=frozenset(),
            table_grants={},
        )

    role_ids = {role.id for role in roles if role.id}
    role_keys = frozenset(role.role_key for role in roles if role.role_key)
    owned_scopes = [scope for scope in user_scopes if scope.user_id == user.id]
    sem_policies = semantic_column_policies or {}

    grants_by_table: dict[str, list[RoleTableGrantRecord]] = {}
    for grant in role_grants:
        if role_ids and grant.role_id and grant.role_id not in role_ids:
            continue
        grants_by_table.setdefault(grant.table_fqn, []).append(grant)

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

        grant_allow_all = any(g.allow_all_rows for g in grants)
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
        fixed_by_col = _merge_fixed_filters(grants)
        required_cols = frozenset(col for grant in grants for col in grant.required_rls_columns)

        # Table-specific user scope overrides wildcard scope for the same column.
        effective_user_filters: dict[str, RowFilter | None] = {}
        for col, scope in wildcard_by_col.items():
            effective_user_filters[col] = _scope_to_row_filter(scope)
        for col, scope in table_by_col.items():
            effective_user_filters[col] = _scope_to_row_filter(scope)

        final_filters: dict[str, RowFilter] = dict(fixed_by_col)
        conflict_empty = False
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
    "RlsScopeInput",
    "RoleRecord",
    "RoleTableGrantRecord",
    "RowFilterSummary",
    "TableGrantSummary",
    "UserRecord",
    "UserRlsScopeRecord",
    "UserStatus",
    "resolve_user_context",
    "summarize_table_grants",
]
