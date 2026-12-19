"""Authentication routes: self-registration, cookie-only login/logout, profile, and demo hints."""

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
from datapilot.api.store import DemoAccountHint, WorkbenchStore
from datapilot.core.errors import FailClosedError

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    """Self-registration payload creating a zero-grant pending_approval account."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    requested_dept: str = Field(default="", max_length=120)
    apply_reason: str = Field(default="", max_length=500)


class LoginRequest(BaseModel):
    """Credential payload verified by runtime.auth_provider (cookie-only session output)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class AuthUserResponse(BaseModel):
    """Public authenticated profile with live resolved roles and table/RLS summary."""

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


class LogoutResponse(BaseModel):
    """Confirmation payload returned after revoking session cookie."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str = "ok"


async def build_auth_user_response(store: WorkbenchStore, user: UserRecord) -> AuthUserResponse:
    """Compute a live AuthUser profile from the user's current roles and RLS grants."""
    ctx = await store.resolve_user_context_for_user(user)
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
    )


@router.post(
    "/register",
    response_model=AuthUserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def register_user(
    body: RegisterRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> AuthUserResponse:
    """Register a new account defaulting to pending_approval with zero roles or table grants."""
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
        created = await runtime.store.create_user(
            email=clean_email,
            display_name=clean_name,
            password_hash=pw_hash,
            dept_id="",
            requested_dept=body.requested_dept.strip(),
            apply_reason=body.apply_reason.strip(),
            is_admin=False,
            status="pending_approval",
        )
    except FailClosedError as exc:
        if exc.code == "EMAIL_ALREADY_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": "该邮箱已注册，请直接登录或更换邮箱。"},
            ) from None
        raise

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

    user_agent = request.headers.get("user-agent", "")
    ip_addr = request.client.host if request.client is not None else ""
    raw_token, _session = await runtime.store.create_session(
        user.id,
        ttl_hours=runtime.settings.session_ttl_hours,
        user_agent=user_agent,
        ip_addr=ip_addr,
    )
    set_session_cookie(response, raw_token, runtime.settings)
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
    """Return the authenticated user's live profile, roles, and resolved table/RLS summary."""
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
    "build_auth_user_response",
    "router",
]
