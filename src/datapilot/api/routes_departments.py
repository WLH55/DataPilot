"""Two-tier self-service department, invitation, member, and ceiling-scoped RBAC routes."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_active_user,
    require_csrf,
)
from datapilot.api.rbac import (
    DepartmentMemberRole,
    DepartmentTableGrantRecord,
    RlsScopeInput,
    RoleTableGrantRecord,
    RowFilterSummary,
    UserRecord,
    enforce_department_table_ceiling,
)
from datapilot.api.routes_auth import AuthUserResponse, build_auth_user_response
from datapilot.api.store import (
    DepartmentInvitationRecord,
    DepartmentMemberDetail,
    DepartmentMembershipSummary,
    DepartmentRecord,
    RoleWithGrants,
    WorkbenchStore,
)
from datapilot.core.errors import FailClosedError
from datapilot.core.security import RowFilter

router = APIRouter(prefix="/api/v1/departments", tags=["departments"])


class CreateDepartmentRequest(BaseModel):
    """Payload for self-service department creation."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=120)
    dept_key: str | None = Field(default=None, max_length=64)
    description: str = Field(default="", max_length=500)


class SwitchActiveDepartmentRequest(BaseModel):
    """Payload for switching the caller's active working department."""

    model_config = ConfigDict(extra="forbid")

    dept_id: str = Field(min_length=1, max_length=120)


class JoinDepartmentRequest(BaseModel):
    """Payload for joining a department via an opaque invitation code."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=128)


class CreateInvitationRequest(BaseModel):
    """Payload for generating an expiring/capped department invitation code."""

    model_config = ConfigDict(extra="forbid")

    max_uses: int | None = Field(default=None, ge=1, le=1000)
    expires_in_hours: int | None = Field(default=168, ge=1, le=8760)


class UpdateMemberRoleRequest(BaseModel):
    """Payload for updating a department member's internal role (owner/admin/member)."""

    model_config = ConfigDict(extra="forbid")

    member_role: DepartmentMemberRole


class RoleTableGrantInput(BaseModel):
    """Validated role-level table grant input shared across platform and department role editors."""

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


class DepartmentRoleCreateRequest(BaseModel):
    """Payload for creating a department-scoped role within the department's table ceiling."""

    model_config = ConfigDict(extra="forbid")

    role_key: str = Field(min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    table_grants: list[RoleTableGrantInput] = Field(default_factory=list)


class DepartmentRoleUpdateRequest(BaseModel):
    """Payload for updating a department-scoped role within the department's table ceiling."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    table_grants: list[RoleTableGrantInput] = Field(default_factory=list)


class UpdateDepartmentMemberPermissionsRequest(BaseModel):
    """Payload for a department admin assigning department-scoped roles and user RLS scopes."""

    model_config = ConfigDict(extra="forbid")

    role_ids: list[str] | None = None
    rls_scopes: list[RlsScopeInput] | None = None


class MyDepartmentsResponse(BaseModel):
    """Caller's department memberships and currently active department."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    active_dept_id: str
    items: list[DepartmentMembershipSummary]


class DepartmentTableGrantItemResponse(BaseModel):
    """Department table ceiling item returned to admins."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    dept_id: str
    table_fqn: str
    allowed_columns: list[str]
    pii_columns: list[str]
    allow_all_columns: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DepartmentRoleGrantResponse(BaseModel):
    """Serialized role table grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    table_fqn: str
    allowed_columns: list[str]
    pii_columns: list[str]
    required_rls_columns: list[str]
    fixed_row_filters: list[RowFilterSummary]
    allow_all_rows: bool


class DepartmentRoleItemResponse(BaseModel):
    """Serialized department-scoped role policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    role_key: str
    display_name: str
    description: str
    dept_id: str | None = None
    is_system: bool
    table_grants: list[DepartmentRoleGrantResponse]


def _serialize_dept_grant(item: DepartmentTableGrantRecord) -> DepartmentTableGrantItemResponse:
    return DepartmentTableGrantItemResponse(
        id=item.id,
        dept_id=item.dept_id,
        table_fqn=item.table_fqn,
        allowed_columns=list(item.allowed_columns),
        pii_columns=list(item.pii_columns),
        allow_all_columns=item.allow_all_columns,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _serialize_role(bundle: RoleWithGrants) -> DepartmentRoleItemResponse:
    r = bundle.role
    return DepartmentRoleItemResponse(
        id=r.id,
        role_key=r.role_key,
        display_name=r.display_name,
        description=r.description,
        dept_id=r.dept_id,
        is_system=r.is_system,
        table_grants=[
            DepartmentRoleGrantResponse(
                id=g.id,
                table_fqn=g.table_fqn,
                allowed_columns=list(g.allowed_columns),
                pii_columns=list(g.pii_columns),
                required_rls_columns=list(g.required_rls_columns),
                fixed_row_filters=[
                    RowFilterSummary(column=rf.column, op=rf.op, values=rf.values)
                    for rf in g.fixed_row_filters
                ],
                allow_all_rows=g.allow_all_rows,
            )
            for g in bundle.table_grants
        ],
    )


async def _require_dept_admin(
    store: WorkbenchStore,
    user: UserRecord,
    dept_id: str,
) -> DepartmentRecord:
    dept = await store.get_department(dept_id)
    if dept is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "DEPARTMENT_NOT_FOUND", "message": f"部门 '{dept_id}' 不存在。"},
        )
    if user.is_admin:
        return dept
    mrole = await store.get_department_membership(dept.id, user.id)
    if mrole not in {"owner", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                "message": "仅该部门管理员或平台超管可执行此操作。",
            },
        )
    return dept


@router.get("", response_model=MyDepartmentsResponse)
async def list_my_departments(
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> MyDepartmentsResponse:
    """List departments the caller belongs to alongside their active department ID."""
    items = await runtime.store.list_user_departments(user.id)
    return MyDepartmentsResponse(active_dept_id=user.dept_id, items=items)


@router.post(
    "",
    response_model=DepartmentRecord,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_department(
    body: CreateDepartmentRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DepartmentRecord:
    """Allow any active user to create a department and become its department owner."""
    try:
        return await runtime.store.create_department(
            display_name=body.display_name,
            dept_key=body.dept_key,
            description=body.description,
            created_by=user.id,
            add_creator_as_owner=True,
            activate_for_creator=True,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_DEPARTMENT_INPUT", "message": str(exc)},
        ) from None
    except FailClosedError as exc:
        if exc.code == "DEPARTMENT_KEY_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": "该部门标识已存在，请更换。"},
            ) from None
        raise


@router.post(
    "/active",
    response_model=AuthUserResponse,
    dependencies=[Depends(require_csrf)],
)
async def switch_active_department(
    body: SwitchActiveDepartmentRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Switch the authenticated user's active department context."""
    updated = await runtime.store.switch_active_department(user.id, body.dept_id)
    return await build_auth_user_response(runtime.store, updated)


@router.post(
    "/join",
    response_model=AuthUserResponse,
    dependencies=[Depends(require_csrf)],
)
async def join_department(
    body: JoinDepartmentRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Join a department using a valid non-expired, non-exhausted invitation code."""
    try:
        await runtime.store.join_department_by_code(user.id, body.code)
    except FailClosedError as exc:
        if exc.code == "INVALID_OR_EXPIRED_INVITATION":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": exc.code, "message": exc.message},
            ) from None
        raise
    refreshed = await runtime.store.get_user_by_id(user.id)
    return await build_auth_user_response(runtime.store, refreshed or user)


@router.get("/{dept_id}/invitations", response_model=list[DepartmentInvitationRecord])
async def list_department_invitations(
    dept_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DepartmentInvitationRecord]:
    """List invitation links/codes belonging to a managed department."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    return await runtime.store.list_invitations(dept.id)


@router.post(
    "/{dept_id}/invitations",
    response_model=DepartmentInvitationRecord,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_department_invitation(
    dept_id: str,
    body: CreateInvitationRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DepartmentInvitationRecord:
    """Generate a new invitation code for a managed department."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    return await runtime.store.create_invitation(
        dept.id,
        created_by=user.id,
        max_uses=body.max_uses,
        expires_in_hours=body.expires_in_hours,
    )


@router.delete(
    "/{dept_id}/invitations/{invitation_id}",
    response_model=DepartmentInvitationRecord,
    dependencies=[Depends(require_csrf)],
)
async def revoke_department_invitation(
    dept_id: str,
    invitation_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DepartmentInvitationRecord:
    """Revoke an existing department invitation immediately."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    return await runtime.store.revoke_invitation(dept.id, invitation_id)


@router.get("/{dept_id}/members", response_model=list[DepartmentMemberDetail])
async def list_department_members(
    dept_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DepartmentMemberDetail]:
    """List members of a managed department."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    return await runtime.store.list_department_members(dept.id, only_dept_roles=not user.is_admin)


@router.patch(
    "/{dept_id}/members/{target_user_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def update_department_member_role(
    dept_id: str,
    target_user_id: str,
    body: UpdateMemberRoleRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Update a department member's internal role (owner/admin/member)."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    target = await runtime.store.get_user_by_id(target_user_id)
    if target is not None and target.is_admin and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "部门管理员无权修改平台超级管理员身份。",
            },
        )
    if not user.is_admin:
        caller_role = await runtime.store.get_department_membership(dept.id, user.id)
        target_role = await runtime.store.get_department_membership(dept.id, target_user_id)
        if caller_role != "owner" and (body.member_role == "owner" or target_role == "owner"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "DEPARTMENT_OWNER_REQUIRED",
                    "message": "仅部门所有者（owner）或平台超管可授予或调整所有者身份。",
                },
            )
    try:
        await runtime.store.update_department_member_role(dept.id, target_user_id, body.member_role)
    except FailClosedError as exc:
        if exc.code == "LAST_DEPARTMENT_OWNER":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": exc.code, "message": "部门至少需要保留一位所有者（owner）。"},
            ) from None
        raise
    return {"status": "ok"}


@router.delete(
    "/{dept_id}/members/{target_user_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def remove_department_member(
    dept_id: str,
    target_user_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Remove a member from the department (preserving last-owner safety)."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    target = await runtime.store.get_user_by_id(target_user_id)
    if target is not None and target.is_admin and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "部门管理员无权移除平台超级管理员。",
            },
        )
    if not user.is_admin:
        caller_role = await runtime.store.get_department_membership(dept.id, user.id)
        target_role = await runtime.store.get_department_membership(dept.id, target_user_id)
        if target_role == "owner" and caller_role != "owner":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "DEPARTMENT_OWNER_REQUIRED",
                    "message": "仅部门所有者（owner）或平台超管可移除所有者。",
                },
            )
    try:
        await runtime.store.remove_department_member(dept.id, target_user_id)
    except FailClosedError as exc:
        if exc.code == "LAST_DEPARTMENT_OWNER":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": exc.code, "message": "无法移除部门的最后一位所有者（owner）。"},
            ) from None
        raise
    return {"status": "ok"}


@router.get("/{dept_id}/table-grants", response_model=list[DepartmentTableGrantItemResponse])
async def list_department_table_grants(
    dept_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DepartmentTableGrantItemResponse]:
    """Inspect the platform-assigned allowed table ceiling for a managed department."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    grants = await runtime.store.get_department_table_grants(dept.id)
    return [_serialize_dept_grant(item) for item in grants]


@router.get("/{dept_id}/roles", response_model=list[DepartmentRoleItemResponse])
async def list_department_roles(
    dept_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DepartmentRoleItemResponse]:
    """List roles scoped strictly to this department."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    bundles = await runtime.store.list_roles(dept_id=dept.id, include_global=False)
    return [_serialize_role(bundle) for bundle in bundles]


@router.post(
    "/{dept_id}/roles",
    response_model=DepartmentRoleItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_department_role(
    dept_id: str,
    body: DepartmentRoleCreateRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DepartmentRoleItemResponse:
    """Create a department-scoped role strictly bounded by department_table_grants."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    ceilings = await runtime.store.get_department_table_grants(dept.id)
    raw_grants = [item.to_record() for item in body.table_grants]
    sem_policies = await runtime.store.get_semantic_column_policies(
        [g.table_fqn for g in raw_grants]
    )
    validated_grants = (
        raw_grants
        if user.is_admin and not ceilings
        else enforce_department_table_ceiling(
            raw_grants, ceilings, semantic_column_policies=sem_policies
        )
    )
    scoped_key = (
        body.role_key.strip().lower()
        if body.role_key.strip().lower().startswith(f"{dept.dept_key}_")
        else f"{dept.dept_key}_{body.role_key.strip().lower()}"
    )
    try:
        bundle = await runtime.store.create_role(
            role_key=scoped_key,
            display_name=body.display_name,
            description=body.description,
            dept_id=dept.id,
            is_system=False,
            table_grants=validated_grants,
        )
    except FailClosedError as exc:
        if exc.code == "ROLE_KEY_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": f"角色标识 '{scoped_key}' 已存在。"},
            ) from None
        raise
    return _serialize_role(bundle)


@router.put(
    "/{dept_id}/roles/{role_id}",
    response_model=DepartmentRoleItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_department_role(
    dept_id: str,
    role_id: str,
    body: DepartmentRoleUpdateRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DepartmentRoleItemResponse:
    """Update a department-scoped role strictly within the department's table ceiling."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    existing = await runtime.store.get_role_by_id(role_id)
    if existing is None or existing.role.dept_id != dept.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                "message": "只能编辑归属于当前部门的角色。",
            },
        )
    ceilings = await runtime.store.get_department_table_grants(dept.id)
    raw_grants = [item.to_record() for item in body.table_grants]
    sem_policies = await runtime.store.get_semantic_column_policies(
        [g.table_fqn for g in raw_grants]
    )
    validated_grants = (
        raw_grants
        if user.is_admin and not ceilings
        else enforce_department_table_ceiling(
            raw_grants, ceilings, semantic_column_policies=sem_policies
        )
    )
    bundle = await runtime.store.update_role_by_id(
        role_id,
        display_name=body.display_name,
        description=body.description,
        table_grants=validated_grants,
    )
    return _serialize_role(bundle)


@router.delete(
    "/{dept_id}/roles/{role_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_department_role(
    dept_id: str,
    role_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a department-scoped non-system role."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    existing = await runtime.store.get_role_by_id(role_id)
    if existing is None or existing.role.dept_id != dept.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                "message": "只能删除归属于当前部门的角色。",
            },
        )
    await runtime.store.delete_role(role_id)
    return {"status": "ok"}


@router.put(
    "/{dept_id}/members/{target_user_id}/permissions",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def update_department_member_permissions(
    dept_id: str,
    target_user_id: str,
    body: UpdateDepartmentMemberPermissionsRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Assign department-scoped roles and ceiling-bounded user RLS scopes to a member."""
    dept = await _require_dept_admin(runtime.store, user, dept_id)
    membership = await runtime.store.get_department_membership(dept.id, target_user_id)
    if membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                "message": "目标用户不是当前部门成员。",
            },
        )
    target_user = await runtime.store.get_user_by_id(target_user_id)
    if target_user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "USER_NOT_FOUND", "message": "目标用户不存在。"},
        )
    if target_user.is_admin and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "部门管理员无权修改平台超级管理员权限。",
            },
        )
    if body.role_ids is not None:
        dept_roles = await runtime.store.list_roles(dept_id=dept.id, include_global=False)
        allowed_dept_role_ids = {b.role.id for b in dept_roles}
        for rid in body.role_ids:
            if rid not in allowed_dept_role_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                        "message": f"角色 '{rid}' 不属于当前部门，禁止越权分配。",
                    },
                )
        existing_roles = await runtime.store.get_user_roles(target_user.id)
        preserved = [r.id for r in existing_roles if r.dept_id != dept.id]
        merged_ids = list(dict.fromkeys([*preserved, *body.role_ids]))
        await runtime.store.set_user_roles(target_user.id, merged_ids)
    if body.rls_scopes is not None:
        if user.is_admin:
            await runtime.store.set_user_rls_scopes(target_user.id, body.rls_scopes)
        else:
            if target_user.id == user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                        "message": "非平台超管禁止修改自身行级权限（RLS）范围。",
                    },
                )
            ceilings = await runtime.store.get_department_table_grants(dept.id)
            ceiling_map = {c.table_fqn: c for c in ceilings}
            for scope in body.rls_scopes:
                if scope.allow_all_rows or scope.table_fqn == "*" or scope.column_name == "*":
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                            "message": (
                                "部门管理员禁止授予全表放行（allow_all_rows）或通配符（*）"
                                "RLS 范围。"
                            ),
                        },
                    )
                ceiling = ceiling_map.get(scope.table_fqn)
                if ceiling is None:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                            "message": f"表 '{scope.table_fqn}' 不在本部门授权表上限范围内。",
                        },
                    )
                if not ceiling.allow_all_columns and scope.column_name not in set(
                    ceiling.allowed_columns
                ):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "DEPARTMENT_SCOPE_FORBIDDEN",
                            "message": (
                                f"列 '{scope.column_name}' 不在表 '{scope.table_fqn}' "
                                "的部门授权列范围内。"
                            ),
                        },
                    )
            await runtime.store.replace_user_rls_scopes_for_tables(
                target_user.id, set(ceiling_map.keys()), body.rls_scopes
            )
    return {"status": "ok"}


__all__ = [
    "CreateDepartmentRequest",
    "CreateInvitationRequest",
    "DepartmentRoleCreateRequest",
    "DepartmentRoleItemResponse",
    "DepartmentRoleUpdateRequest",
    "DepartmentTableGrantItemResponse",
    "JoinDepartmentRequest",
    "MyDepartmentsResponse",
    "RoleTableGrantInput",
    "SwitchActiveDepartmentRequest",
    "UpdateDepartmentMemberPermissionsRequest",
    "UpdateMemberRoleRequest",
    "router",
]
