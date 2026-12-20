"""Administrator-only routes for user provisioning, RBAC/RLS permissions, and read-only audit."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.auth import hash_password, normalize_email
from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_admin_user,
    require_csrf,
)
from datapilot.api.rbac import (
    RlsScopeInput,
    RoleRecord,
    RoleTableGrantRecord,
    RowFilterSummary,
    UserRecord,
    UserRlsScopeRecord,
    UserStatus,
)
from datapilot.api.store import (
    RoleWithGrants,
    WorkbenchStore,
)
from datapilot.core.errors import FailClosedError
from datapilot.core.security import FilterScalar, RowFilter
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


class RoleTableGrantInput(BaseModel):
    """Validated role-level table grant input for RBAC role editors."""

    model_config = ConfigDict(extra="forbid")

    table_fqn: str = Field(min_length=1, max_length=200)
    allowed_columns: list[str] = Field(default_factory=list)
    pii_columns: list[str] = Field(default_factory=list)
    required_rls_columns: list[str] = Field(default_factory=list)
    fixed_row_filters: list[RowFilter] = Field(default_factory=list)
    allow_all_rows: bool = False

    def to_record(self) -> RoleTableGrantRecord:
        return RoleTableGrantRecord(
            table_fqn=self.table_fqn,
            allowed_columns=tuple(self.allowed_columns),
            pii_columns=tuple(self.pii_columns),
            required_rls_columns=tuple(self.required_rls_columns),
            fixed_row_filters=tuple(self.fixed_row_filters),
            allow_all_rows=self.allow_all_rows,
        )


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


class AdminCreateUserRequest(BaseModel):
    """Super-admin direct user creation payload."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    dept_id: str = Field(default="", max_length=120)
    is_admin: bool = False
    role_ids: list[str] = Field(default_factory=list)
    rls_scopes: list[RlsScopeInput] = Field(default_factory=list)


class AdminResetPasswordRequest(BaseModel):
    """Super-admin password reset payload."""

    model_config = ConfigDict(extra="forbid")

    new_password: str = Field(min_length=8, max_length=128)


class AdminRoleCreateRequest(BaseModel):
    """Super-admin role creation payload."""

    model_config = ConfigDict(extra="forbid")

    role_key: str = Field(min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    table_grants: list[RoleTableGrantInput] = Field(default_factory=list)


class AdminRoleUpdateRequest(BaseModel):
    """Super-admin role update payload."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    table_grants: list[RoleTableGrantInput] = Field(default_factory=list)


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
    spans_json: list[dict[str, Any]] = Field(default_factory=list)
    started_at: datetime
    finished_at: datetime | None = None


class PaginatedAuditTracesResponse(BaseModel):
    """Paginated read-only audit traces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[AuditTraceItemResponse]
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


def _build_admin_user_item(
    user: UserRecord,
    roles_list: list[RoleRecord],
    scopes_list: list[UserRlsScopeRecord],
) -> AdminUserItemResponse:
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


async def _serialize_admin_user(store: WorkbenchStore, user: UserRecord) -> AdminUserItemResponse:
    roles_list = await store.get_user_roles(user.id)
    scopes_list = await store.get_user_rls_scopes(user.id)
    return _build_admin_user_item(user, roles_list, scopes_list)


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
        spans_json=list(trace.spans_json),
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
    roles_by_user, scopes_by_user = await runtime.store.get_users_access_batch(
        [record.id for record in user_records]
    )
    items = [
        _build_admin_user_item(
            record,
            roles_by_user.get(record.id, []),
            scopes_by_user.get(record.id, []),
        )
        for record in user_records
    ]
    return PaginatedAdminUsersResponse(items=items, total=total, offset=offset, limit=limit)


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


@router.post(
    "/users",
    response_model=AdminUserItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_admin_user(
    body: AdminCreateUserRequest,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AdminUserItemResponse:
    """Create an active user directly from the admin console."""
    try:
        clean_email = normalize_email(body.email)
        pw_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_USER_INPUT", "message": str(exc)},
        ) from None
    created = await runtime.store.create_user_with_access(
        email=clean_email,
        display_name=body.display_name,
        password_hash=pw_hash,
        dept_id=body.dept_id.strip(),
        is_admin=body.is_admin,
        approved_by=admin.id,
        role_ids=body.role_ids,
        rls_scopes=body.rls_scopes,
    )
    return await _serialize_admin_user(runtime.store, created)


@router.post(
    "/users/{user_id}/reset-password",
    response_model=AdminUserItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def reset_admin_user_password(
    user_id: str,
    body: AdminResetPasswordRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AdminUserItemResponse:
    """Reset a user's password and immediately revoke all of their active sessions."""
    try:
        pw_hash = hash_password(body.new_password)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_PASSWORD", "message": str(exc)},
        ) from None
    updated = await runtime.store.reset_user_password(user_id, pw_hash)
    return await _serialize_admin_user(runtime.store, updated)


@router.get("/roles", response_model=list[RolePolicyItemResponse])
async def list_admin_roles(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[RolePolicyItemResponse]:
    """Return RBAC roles bundled with their table, column, PII, and RLS policies."""
    bundles = await runtime.store.list_roles()
    return [_serialize_role_policy(bundle) for bundle in bundles]


@router.post(
    "/roles",
    response_model=RolePolicyItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_admin_role(
    body: AdminRoleCreateRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> RolePolicyItemResponse:
    """Create a new RBAC role with table grants."""
    clean_key = body.role_key.strip().lower()
    try:
        bundle = await runtime.store.create_role(
            role_key=clean_key,
            display_name=body.display_name,
            description=body.description,
            is_system=False,
            table_grants=[item.to_record() for item in body.table_grants],
        )
    except FailClosedError as exc:
        if exc.code == "ROLE_KEY_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": f"角色标识 '{clean_key}' 已存在。"},
            ) from None
        raise
    return _serialize_role_policy(bundle)


@router.put(
    "/roles/{role_id}",
    response_model=RolePolicyItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_admin_role(
    role_id: str,
    body: AdminRoleUpdateRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> RolePolicyItemResponse:
    """Update an existing role's display metadata and table/column/PII/RLS grants."""
    bundle = await runtime.store.update_role_by_id(
        role_id,
        display_name=body.display_name,
        description=body.description,
        table_grants=[item.to_record() for item in body.table_grants],
    )
    return _serialize_role_policy(bundle)


@router.delete(
    "/roles/{role_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_admin_role(
    role_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a non-system role (system roles are protected)."""
    try:
        await runtime.store.delete_role(role_id)
    except FailClosedError as exc:
        if exc.code == "SYSTEM_ROLE_PROTECTED":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": exc.code, "message": "内置系统角色不允许删除。"},
            ) from None
        raise
    return {"status": "ok"}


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


__all__ = [
    "AdminUserItemResponse",
    "AuditTraceItemResponse",
    "PaginatedAdminUsersResponse",
    "PaginatedAuditTracesResponse",
    "PaginatedSqlAuditResponse",
    "RolePolicyItemResponse",
    "RoleTableGrantInput",
    "RoleTableGrantPolicyResponse",
    "UpdateUserPermissionsRequest",
    "UpdateUserStatusRequest",
    "UserRlsScopeItemResponse",
    "router",
]
