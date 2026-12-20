"""Authentication routes: cold-start /setup, immediate-active registration, cookie session auth."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.auth import (
    clear_session_cookie,
    hash_password,
    normalize_email,
    set_session_cookie,
)
from datapilot.api.bootstrap import ensure_default_roles
from datapilot.api.deps import (
    WorkbenchRuntime,
    get_authenticated_user,
    get_runtime,
    require_csrf,
)
from datapilot.api.rbac import (
    TableGrantSummary,
    UserRecord,
    UserStatus,
    summarize_table_grants,
)
from datapilot.api.store import (
    DemoAccountHint,
    DepartmentMembershipSummary,
    WorkbenchStore,
)
from datapilot.core.errors import FailClosedError

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class SetupStatusResponse(BaseModel):
    """Cold-start indicator telling the UI whether the first super-admin must be initialized."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    needs_setup: bool


class SetupAdminRequest(BaseModel):
    """Cold-start payload for creating the initial super-admin when zero users exist."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    initial_department_name: str = Field(default="", max_length=120)


class RegisterRequest(BaseModel):
    """Self-registration payload creating an immediate-active zero-grant account."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    invite_code: str = Field(default="", max_length=120)
    requested_dept: str = Field(default="", max_length=120)
    apply_reason: str = Field(default="", max_length=500)


class LoginRequest(BaseModel):
    """Credential payload verified by runtime.auth_provider (cookie-only session output)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class AuthUserResponse(BaseModel):
    """Public authenticated profile with live resolved roles, grants, and department memberships."""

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
    table_grants_summary: list[TableGrantSummary]
    departments: list[DepartmentMembershipSummary] = Field(default_factory=list)
    managed_departments: list[DepartmentMembershipSummary] = Field(default_factory=list)


class LogoutResponse(BaseModel):
    """Confirmation payload returned after revoking session cookie."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str = "ok"


async def build_auth_user_response(store: WorkbenchStore, user: UserRecord) -> AuthUserResponse:
    """Compute a live AuthUser profile from the user's current roles, grants, and departments."""
    ctx = await store.resolve_user_context_for_user(user)
    memberships = await store.list_user_departments(user.id)
    managed = [m for m in memberships if m.member_role in {"owner", "admin"}]
    return AuthUserResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        dept_id=user.dept_id,
        requested_dept=user.requested_dept,
        apply_reason=user.apply_reason,
        is_admin=user.is_admin,
        status=user.status,
        roles=sorted(ctx.roles),
        table_grants_summary=summarize_table_grants(ctx),
        departments=memberships,
        managed_departments=managed,
    )


async def _issue_cookie_for_user(
    runtime: WorkbenchRuntime,
    request: Request,
    response: Response,
    user: UserRecord,
) -> None:
    user_agent = request.headers.get("user-agent", "")
    ip_addr = request.client.host if request.client is not None else ""
    raw_token, _session = await runtime.store.create_session(
        user.id,
        ttl_hours=runtime.settings.session_ttl_hours,
        user_agent=user_agent,
        ip_addr=ip_addr,
    )
    set_session_cookie(response, raw_token, runtime.settings)


@router.get("/setup-status", response_model=SetupStatusResponse)
async def get_setup_status(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> SetupStatusResponse:
    """Return whether the deployment still has zero users and requires /setup."""
    return SetupStatusResponse(needs_setup=not (await runtime.store.has_any_users()))


@router.post(
    "/setup",
    response_model=AuthUserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def setup_initial_admin(
    body: SetupAdminRequest,
    request: Request,
    response: Response,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Atomically initialize the first super-admin when zero users exist, then lock permanently."""
    # Short-circuit before password hashing or role setup to prevent unauthenticated CPU/DB DoS.
    if await runtime.store.has_any_users():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "SETUP_ALREADY_COMPLETED",
                "message": "系统已完成管理员初始化，无法重复创建。",
            },
        )
    try:
        clean_email = normalize_email(body.email)
        clean_name = body.display_name.strip()
        if not clean_name:
            raise ValueError("Display name must be non-empty.")
        pw_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_SETUP_INPUT", "message": str(exc)},
        ) from None

    roles_map = await ensure_default_roles(runtime.store)
    admin_role_id = roles_map["admin_analyst"].role.id
    try:
        created, _dept = await runtime.store.setup_first_admin(
            email=clean_email,
            display_name=clean_name,
            password_hash=pw_hash,
            initial_department_name=body.initial_department_name,
            admin_role_id=admin_role_id,
        )
    except FailClosedError as exc:
        if exc.code == "SETUP_ALREADY_COMPLETED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": "系统已完成管理员初始化，无法重复创建。"},
            ) from None
        raise

    await _issue_cookie_for_user(runtime, request, response, created)
    return await build_auth_user_response(runtime.store, created)


@router.post(
    "/register",
    response_model=AuthUserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def register_user(
    body: RegisterRequest,
    request: Request,
    response: Response,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Register an immediate-active zero-grant account (joining a department if invite is valid)."""
    try:
        clean_email = normalize_email(body.email)
        clean_name = body.display_name.strip()
        if not clean_name:
            raise ValueError("Display name must be non-empty.")
        pw_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_REGISTRATION_INPUT", "message": str(exc)},
        ) from None

    try:
        created = await runtime.store.register_user_with_optional_invite(
            email=clean_email,
            display_name=clean_name,
            password_hash=pw_hash,
            invite_code=body.invite_code,
            requested_dept=body.requested_dept,
            apply_reason=body.apply_reason,
        )
    except FailClosedError as exc:
        if exc.code == "SETUP_REQUIRED":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": exc.code,
                    "message": "系统尚未初始化管理员，请先前往 /setup 完成首次配置。",
                },
            ) from None
        if exc.code == "EMAIL_ALREADY_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": "该邮箱已注册，请直接登录或更换邮箱。"},
            ) from None
        if exc.code == "INVALID_OR_EXPIRED_INVITATION":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": exc.code, "message": exc.message},
            ) from None
        raise

    await _issue_cookie_for_user(runtime, request, response, created)
    return await build_auth_user_response(runtime.store, created)


@router.post(
    "/login",
    response_model=AuthUserResponse,
    dependencies=[Depends(require_csrf)],
)
async def login_user(
    body: LoginRequest,
    request: Request,
    response: Response,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Authenticate credentials and issue an HttpOnly opaque session cookie (never in JSON body)."""
    identity = await runtime.auth_provider.authenticate(body.email, body.password)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "邮箱或密码错误。"},
        )
    if identity.status in {"disabled", "rejected"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ACCOUNT_DISABLED",
                "message": f"账号状态为 '{identity.status}'，无法登录工作台。",
            },
        )

    user = await runtime.store.get_user_by_id(identity.user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "账号不存在或已被移除。"},
        )
    if user.status in {"disabled", "rejected"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ACCOUNT_DISABLED",
                "message": f"账号状态为 '{user.status}'，无法登录工作台。",
            },
        )

    await _issue_cookie_for_user(runtime, request, response, user)
    return await build_auth_user_response(runtime.store, user)


@router.post(
    "/logout",
    response_model=LogoutResponse,
    dependencies=[Depends(require_csrf)],
)
async def logout_user(
    request: Request,
    response: Response,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> LogoutResponse:
    """Revoke the current opaque session token hash in PG and clear the HttpOnly cookie."""
    raw_token = request.cookies.get(runtime.settings.session_cookie_name)
    if raw_token and raw_token.strip():
        await runtime.store.revoke_session(raw_token)
    clear_session_cookie(response, runtime.settings)
    return LogoutResponse()


@router.get("/me", response_model=AuthUserResponse)
async def get_me(
    user: Annotated[UserRecord, Depends(get_authenticated_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Return the authenticated user's live profile, roles, grants, and department memberships."""
    return await build_auth_user_response(runtime.store, user)


@router.get("/demo-accounts", response_model=list[DemoAccountHint])
async def list_demo_accounts(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DemoAccountHint]:
    """Return non-secret demo account hints strictly in dev/test when explicitly enabled."""
    if not (runtime.settings.dev_mode_enabled and runtime.settings.enable_dev_demo_hints):
        return []
    return list(runtime.demo_hints)


__all__ = [
    "AuthUserResponse",
    "LoginRequest",
    "LogoutResponse",
    "RegisterRequest",
    "SetupAdminRequest",
    "SetupStatusResponse",
    "build_auth_user_response",
    "router",
]
