"""Shared FastAPI dependencies, auth seam, and centralized HTTP error mapping."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.settings import ApiSettings
from datapilot.core.errors import ConfigurationError, DataPilotError, NotFoundError
from datapilot.data.executor import SafeQueryExecutor
from datapilot.llm.embedding import EmbeddingClient, EmbeddingError
from datapilot.semantic.errors import ProposalConflictError, PublishError, YamlImportError
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import SemanticRetriever
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore


@dataclass(slots=True)
class ApiServices:
    """Application-scoped stores and services attached to FastAPI app.state."""

    settings: ApiSettings
    engine: AsyncEngine
    asset_store: SemanticAssetStore
    warehouse_store: WarehouseSyncStore
    proposal_store: SemanticProposalStore
    retriever: SemanticRetriever
    executor: SafeQueryExecutor
    embedder: EmbeddingClient | None = None
    owns_engine: bool = True


def get_services(request: Request) -> ApiServices:
    """Return the initialized ApiServices container from app state."""
    services: ApiServices = request.app.state.services
    return services


def require_admin_auth(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Single replaceable auth seam for governance routes (future SSO/RBAC hook).

    - When DATAPILOT_ADMIN_TOKEN is set: require matching Bearer token via constant-time compare.
    - When unset: fail closed (503) unless DATAPILOT_DEV_ALLOW_ANONYMOUS=true is explicitly set.
    """
    settings = get_services(request).settings
    expected = (settings.admin_token or "").strip()
    if not expected:
        if settings.dev_allow_anonymous:
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="治理后台尚未配置访问令牌 (DATAPILOT_ADMIN_TOKEN)，已按默认安全策略拒绝访问",
        )

    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少认证令牌，请在 Authorization 请求头提供 Bearer Token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="认证请求头格式无效，须为 Authorization: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    provided = parts[1].strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="治理访问令牌无效，请重新输入",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_actor(
    x_actor: Annotated[str | None, Header(alias="X-Actor")] = None,
) -> str:
    """Require non-empty caller attribution header (supports percent-encoded UTF-8 names)."""
    decoded = unquote(x_actor or "")
    cleaned = decoded.strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="写操作必须在请求头中提供操作人署名 X-Actor",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="操作人署名 X-Actor 包含非法控制字符",
        )
    if len(cleaned) > 64:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="操作人署名 X-Actor 长度不能超过 64 个字符",
        )
    return cleaned


ServicesDep = Annotated[ApiServices, Depends(get_services)]
ActorDep = Annotated[str, Depends(require_actor)]
OptionalActorHeader = Annotated[str | None, Header(alias="X-Actor")]


def register_exception_handlers(app: FastAPI) -> None:
    """Map domain and validation exceptions into deterministic JSON HTTP responses."""

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ProposalConflictError)
    async def _handle_conflict(_request: Request, exc: ProposalConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(PublishError)
    async def _handle_publish_error(_request: Request, exc: PublishError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "issues": list(exc.issues)},
        )

    @app.exception_handler(YamlImportError)
    async def _handle_yaml_error(_request: Request, exc: YamlImportError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "issues": list(exc.issues)},
        )

    @app.exception_handler(ConfigurationError)
    async def _handle_config_error(_request: Request, exc: ConfigurationError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(EmbeddingError)
    async def _handle_embedding_error(_request: Request, exc: EmbeddingError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @app.exception_handler(DataPilotError)
    async def _handle_datapilot_error(_request: Request, exc: DataPilotError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    async def _handle_pydantic_error(_request: Request, exc: ValidationError) -> JSONResponse:
        issues = [
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={"detail": "数据校验失败", "issues": issues},
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
