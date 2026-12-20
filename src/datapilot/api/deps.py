"""FastAPI runtime container and cookie/CSRF/RBAC dependency providers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from datapilot.agent.state import SemanticStoreProtocol
from datapilot.api.auth import AuthProvider, verify_csrf
from datapilot.api.config import ApiSettings
from datapilot.api.rbac import UserRecord
from datapilot.api.runtime_reload import RuntimeReloader
from datapilot.api.store import DemoAccountHint, WorkbenchStore
from datapilot.core.security import CredentialCipher, UserContext
from datapilot.data.adapters.base import WarehouseAdapter
from datapilot.data.storage import ParquetStore
from datapilot.db.datasources import DatasourceRepository
from datapilot.db.llm_configs import LlmConfigRepository
from datapilot.llm import LlmRouter, LlmSettings
from datapilot.memory.lineage import LineageManager
from datapilot.memory.preferences import PreferenceManager
from datapilot.observability.audit import AuditStore
from datapilot.semantic.store import SemanticStore


@dataclass(slots=True)
class WorkbenchRuntime:
    """Shared application services held on FastAPI app.state.runtime."""

    settings: ApiSettings
    store: WorkbenchStore
    auth_provider: AuthProvider
    orchestrator: Any = None
    preference_manager: PreferenceManager | None = None
    lineage_manager: LineageManager | None = None
    audit_store: AuditStore | None = None
    semantic_store: SemanticStore | SemanticStoreProtocol | None = None
    parquet_store: ParquetStore | None = None
    demo_hints: tuple[DemoAccountHint, ...] = ()
    datasource_repo: DatasourceRepository | None = None
    llm_config_repo: LlmConfigRepository | None = None
    llm_router: LlmRouter | None = None
    env_llm_settings: LlmSettings | None = None
    runtime_reloader: RuntimeReloader | None = None
    cipher: CredentialCipher | None = None
    adapters: dict[str, WarehouseAdapter] | None = None


def get_runtime(request: Request) -> WorkbenchRuntime:
    """Resolve the initialized WorkbenchRuntime from app.state."""
    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, WorkbenchRuntime):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "RUNTIME_NOT_INITIALIZED",
                "message": "Workbench runtime is not initialized.",
            },
        )
    return runtime


def require_csrf(
    request: Request,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> None:
    """Enforce custom header + Origin CSRF checks on mutating endpoints."""
    verify_csrf(request, runtime.settings)


async def get_authenticated_user(
    request: Request,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> UserRecord:
    """Authenticate exclusively via HttpOnly opaque session cookie (NO Bearer path)."""
    raw_token = request.cookies.get(runtime.settings.session_cookie_name)
    if not raw_token or not raw_token.strip():
        raise HTTPException(
            status_code=401,
            detail={
                "code": "UNAUTHORIZED",
                "message": "Authentication cookie is missing.",
            },
        )
    resolved = await runtime.store.get_session_user(raw_token)
    if resolved is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "SESSION_INVALID",
                "message": "Session is invalid, revoked, or expired.",
            },
        )
    user, _session = resolved
    if user.status in {"disabled", "rejected"}:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ACCOUNT_DISABLED",
                "message": f"Account status '{user.status}' cannot access the workbench.",
            },
        )
    return user


async def require_active_user(
    user: Annotated[UserRecord, Depends(get_authenticated_user)],
) -> UserRecord:
    """Require an active (admin-approved) account; block pending_approval with 403."""
    if user.status != "active":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ACCOUNT_NOT_ACTIVE",
                "message": "Account is awaiting administrator approval.",
            },
        )
    return user


async def require_admin_user(
    user: Annotated[UserRecord, Depends(require_active_user)],
) -> UserRecord:
    """Require an active administrator account for all /api/v1/admin/* endpoints."""
    if not user.is_admin:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "Administrator privileges are required.",
            },
        )
    return user


async def get_current_user_context(
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> UserContext:
    """Compute a fresh Fail-Closed UserContext per request for immediate RBAC/RLS effect."""
    return await runtime.store.resolve_user_context_for_user(user)


__all__ = [
    "WorkbenchRuntime",
    "get_authenticated_user",
    "get_current_user_context",
    "get_runtime",
    "require_active_user",
    "require_admin_user",
    "require_csrf",
]
