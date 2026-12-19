"""Administrator-only routes for user approval, RBAC/RLS permissions, and read-only audit/assets."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_admin_user,
    require_csrf,
)
from datapilot.api.rbac import (
    RlsScopeInput,
    RowFilterSummary,
    UserRecord,
    UserRlsScopeRecord,
    UserStatus,
)
from datapilot.api.store import (
    DatasourceAssetSummary,
    RoleWithGrants,
    SemanticTableAssetSummary,
    WorkbenchStore,
)
from datapilot.core.security import FilterScalar
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin_user)],
)


class UserRlsScopeItemResponse(BaseModel):
    """Persisted user-level RLS scope item matching web/src/lib/types.ts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    user_id: str
    table_fqn: str
    column_name: str
    op: Literal["eq", "in"]
    values: list[FilterScalar]
    allow_all_rows: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AdminUserItemResponse(BaseModel):
    """Admin user management row including assigned roles, role_ids, and RLS scopes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    email: str
    display_name: str
    dept_id: str
    requested_dept: str
    apply_reason: str
    is_admin: bool
    status: UserStatus
    roles: list[str]
    role_ids: list[str]
    rls_scopes: list[UserRlsScopeItemResponse]
    approved_by: str | None = None
    approved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PaginatedAdminUsersResponse(BaseModel):
    """Paginated admin user list."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[AdminUserItemResponse]
    total: int
    offset: int
    limit: int


class ApproveUserRequest(BaseModel):
    """Admin approval payload assigning department, roles, RLS scopes, and optional admin flag."""

    model_config = ConfigDict(extra="forbid")

    dept_id: str = Field(min_length=1, max_length=120)
    role_ids: list[str] = Field(default_factory=list)
    rls_scopes: list[RlsScopeInput] = Field(default_factory=list)
    is_admin: bool | None = None


class RejectUserRequest(BaseModel):
    """Optional rejection reason payload."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


class UpdateUserPermissionsRequest(BaseModel):
    """Live RBAC/RLS update payload taking immediate effect on next request."""

    model_config = ConfigDict(extra="forbid")

    dept_id: str | None = Field(default=None, max_length=120)
    role_ids: list[str] | None = None
    rls_scopes: list[RlsScopeInput] | None = None
    is_admin: bool | None = None


class UpdateUserStatusRequest(BaseModel):
    """Account enable/disable payload."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "disabled"]


class RoleTableGrantPolicyResponse(BaseModel):
    """Role table/column/PII policy matching web/src/lib/types.ts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    table_fqn: str
    allowed_columns: list[str]
    pii_columns: list[str]
    required_rls_columns: list[str]
    fixed_row_filters: list[RowFilterSummary]
    allow_all_rows: bool


class RolePolicyItemResponse(BaseModel):
    """Flattened RBAC role policy with table grants matching web/src/lib/types.ts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    role_key: str
    display_name: str
    description: str
    is_system: bool
    table_grants: list[RoleTableGrantPolicyResponse]


class PaginatedSqlAuditResponse(BaseModel):
    """Paginated read-only SQL audit logs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[SqlAuditRecord]
    total: int
    offset: int
    limit: int


class AuditTraceItemResponse(BaseModel):
    """Read-only audit trace summary matching web/src/lib/types.ts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: str
    session_id: str
    user_id: str
    dept_id: str
    request_text: str
    mode: str
    status: str
    error_code: str | None = None
    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    started_at: datetime
    finished_at: datetime | None = None


class PaginatedAuditTracesResponse(BaseModel):
    """Paginated read-only audit traces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[AuditTraceItemResponse]
    total: int
    offset: int
    limit: int


class PaginatedDatasourcesResponse(BaseModel):
    """Paginated read-only datasource assets (strictly excluding passwords)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[DatasourceAssetSummary]
    total: int
    offset: int
    limit: int


class PaginatedSemanticTablesResponse(BaseModel):
    """Paginated read-only semantic table assets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[SemanticTableAssetSummary]
    total: int
    offset: int
    limit: int


def _serialize_scope(scope: UserRlsScopeRecord) -> UserRlsScopeItemResponse:
    return UserRlsScopeItemResponse(
        id=scope.id,
        user_id=scope.user_id,
        table_fqn=scope.table_fqn,
        column_name=scope.column_name,
        op=scope.op,
        values=list(scope.values),
        allow_all_rows=scope.allow_all_rows,
        created_at=scope.created_at,
        updated_at=scope.updated_at,
    )


async def _serialize_admin_user(store: WorkbenchStore, user: UserRecord) -> AdminUserItemResponse:
    roles_list = await store.get_user_roles(user.id)
    scopes_list = await store.get_user_rls_scopes(user.id)
    return AdminUserItemResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        dept_id=user.dept_id,
        requested_dept=user.requested_dept,
        apply_reason=user.apply_reason,
        is_admin=user.is_admin,
        status=user.status,
        roles=[role.role_key for role in roles_list],
        role_ids=[role.id for role in roles_list],
        rls_scopes=[_serialize_scope(scope) for scope in scopes_list],
        approved_by=user.approved_by,
        approved_at=user.approved_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def _serialize_role_policy(bundle: RoleWithGrants) -> RolePolicyItemResponse:
    role = bundle.role
    return RolePolicyItemResponse(
        id=role.id,
        role_key=role.role_key,
        display_name=role.display_name,
        description=role.description,
        is_system=role.is_system,
        table_grants=[
            RoleTableGrantPolicyResponse(
                id=grant.id,
                table_fqn=grant.table_fqn,
                allowed_columns=list(grant.allowed_columns),
                pii_columns=list(grant.pii_columns),
                required_rls_columns=list(grant.required_rls_columns),
                fixed_row_filters=[
                    RowFilterSummary(column=rf.column, op=rf.op, values=rf.values)
                    for rf in grant.fixed_row_filters
                ],
                allow_all_rows=grant.allow_all_rows,
            )
            for grant in bundle.table_grants
        ],
    )


def _serialize_audit_trace(trace: AuditTraceRecord) -> AuditTraceItemResponse:
    return AuditTraceItemResponse(
        trace_id=trace.trace_id,
        session_id=trace.session_id,
        user_id=trace.user_id,
        dept_id=trace.dept_id,
        request_text=trace.request_text,
        mode=trace.mode,
        status=trace.status,
        error_code=trace.error_code,
        total_tokens=trace.total_tokens,
        prompt_tokens=trace.prompt_tokens,
        completion_tokens=trace.completion_tokens,
        latency_ms=trace.latency_ms,
        started_at=trace.started_at,
        finished_at=trace.finished_at,
    )


@router.get("/users", response_model=PaginatedAdminUsersResponse)
async def list_admin_users(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    user_status: Annotated[UserStatus | None, Query(alias="status")] = None,
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedAdminUsersResponse:
    """List accounts with roles and user-level RLS scopes for admin review."""
    user_records, total = await runtime.store.list_users(
        status=user_status,
        search=search,
        limit=limit,
        offset=offset,
    )
    items = [await _serialize_admin_user(runtime.store, record) for record in user_records]
    return PaginatedAdminUsersResponse(items=items, total=total, offset=offset, limit=limit)


@router.post(
    "/users/{user_id}/approve",
    response_model=AdminUserItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def approve_user(
    user_id: str,
    body: ApproveUserRequest,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AdminUserItemResponse:
    """Approve a pending account and immediately bind department, roles, and RLS scopes."""
    if user_id.strip() == admin.id and body.is_admin is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "CANNOT_REMOVE_OWN_ADMIN",
                "message": "Administrators cannot revoke their own admin privileges.",
            },
        )
    updated = await runtime.store.approve_user(
        user_id,
        approved_by=admin.id,
        dept_id=body.dept_id,
        role_ids=body.role_ids,
        rls_scopes=body.rls_scopes,
        is_admin=body.is_admin,
    )
    return await _serialize_admin_user(runtime.store, updated)


@router.post(
    "/users/{user_id}/reject",
    response_model=AdminUserItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def reject_user(
    user_id: str,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    body: RejectUserRequest | None = None,
) -> AdminUserItemResponse:
    """Reject an account registration and revoke any active sessions."""
    if user_id.strip() == admin.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "CANNOT_DISABLE_SELF",
                "message": "Administrators cannot reject their own active account.",
            },
        )
    reason = body.reason if body is not None and body.reason is not None else ""
    updated = await runtime.store.reject_user(user_id, rejected_by=admin.id, reason=reason)
    return await _serialize_admin_user(runtime.store, updated)


@router.patch(
    "/users/{user_id}/permissions",
    response_model=AdminUserItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_user_permissions(
    user_id: str,
    body: UpdateUserPermissionsRequest,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AdminUserItemResponse:
    """Update department, roles, RLS scopes, or admin status with immediate effect."""
    if user_id.strip() == admin.id and body.is_admin is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "CANNOT_REMOVE_OWN_ADMIN",
                "message": "Administrators cannot revoke their own administrator privilege.",
            },
        )
    updated = await runtime.store.update_user_permissions(
        user_id,
        dept_id=body.dept_id,
        role_ids=body.role_ids,
        rls_scopes=body.rls_scopes,
        is_admin=body.is_admin,
        actor_user_id=admin.id,
    )
    return await _serialize_admin_user(runtime.store, updated)


@router.patch(
    "/users/{user_id}/status",
    response_model=AdminUserItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_user_status(
    user_id: str,
    body: UpdateUserStatusRequest,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AdminUserItemResponse:
    """Enable or disable a user account (revoking sessions immediately on disable)."""
    updated = await runtime.store.update_user_status(
        user_id,
        status=body.status,
        actor_user_id=admin.id,
    )
    return await _serialize_admin_user(runtime.store, updated)


@router.get("/roles", response_model=list[RolePolicyItemResponse])
async def list_admin_roles(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[RolePolicyItemResponse]:
    """Return all RBAC roles bundled with their table, column, PII, and RLS policies."""
    bundles = await runtime.store.list_roles()
    return [_serialize_role_policy(bundle) for bundle in bundles]


@router.get("/audit/sql", response_model=PaginatedSqlAuditResponse)
async def list_sql_audit_logs(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    decision: Literal["allowed", "blocked", "error"] | None = Query(default=None),
    user_id: str | None = Query(default=None),
    trace_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedSqlAuditResponse:
    """Return paginated read-only SQL execution and guardrail audit logs."""
    items, total = await runtime.store.list_sql_audit_logs(
        user_id=user_id,
        decision=decision,
        trace_id=trace_id,
        limit=limit,
        offset=offset,
    )
    return PaginatedSqlAuditResponse(items=items, total=total, offset=offset, limit=limit)


@router.get("/audit/traces", response_model=PaginatedAuditTracesResponse)
async def list_audit_traces(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    trace_status: Annotated[str | None, Query(alias="status")] = None,
    user_id: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedAuditTracesResponse:
    """Return paginated read-only agent execution trace records."""
    items, total = await runtime.store.list_audit_traces(
        user_id=user_id,
        mode=mode,
        status=trace_status,
        limit=limit,
        offset=offset,
    )
    return PaginatedAuditTracesResponse(
        items=[_serialize_audit_trace(item) for item in items],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get("/assets/datasources", response_model=PaginatedDatasourcesResponse)
async def list_datasource_assets(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedDatasourcesResponse:
    """Return paginated read-only datasource summaries strictly omitting passwords."""
    items, total = await runtime.store.list_datasources_summary(limit=limit, offset=offset)
    return PaginatedDatasourcesResponse(items=items, total=total, offset=offset, limit=limit)


@router.get("/assets/tables", response_model=PaginatedSemanticTablesResponse)
async def list_semantic_table_assets(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    datasource_id: str | None = Query(default=None),
    table_status: Annotated[str | None, Query(alias="status")] = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedSemanticTablesResponse:
    """Return paginated read-only semantic table catalog overview."""
    items, total = await runtime.store.list_semantic_tables_summary(
        datasource_id=datasource_id,
        status=table_status,
        limit=limit,
        offset=offset,
    )
    return PaginatedSemanticTablesResponse(items=items, total=total, offset=offset, limit=limit)


__all__ = [
    "AdminUserItemResponse",
    "ApproveUserRequest",
    "AuditTraceItemResponse",
    "PaginatedAdminUsersResponse",
    "PaginatedAuditTracesResponse",
    "PaginatedDatasourcesResponse",
    "PaginatedSemanticTablesResponse",
    "PaginatedSqlAuditResponse",
    "RejectUserRequest",
    "RolePolicyItemResponse",
    "RoleTableGrantPolicyResponse",
    "UpdateUserPermissionsRequest",
    "UpdateUserStatusRequest",
    "UserRlsScopeItemResponse",
    "router",
]
