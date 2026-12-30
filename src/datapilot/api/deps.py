"""Shared FastAPI dependencies, service assembly, auth seam, and HTTP error mapping."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from datapilot.agent.policy import FastPolicy
from datapilot.agent.prompts import DomainSummary
from datapilot.agent.runner import AgentRunner, InMemorySessionStore
from datapilot.api.responses import (
    error_response,
    format_http_exception_detail,
    get_request_id,
    http_status_to_error_code,
)
from datapilot.api.settings import ApiSettings
from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta, SessionStore
from datapilot.core.env import load_env_mapping
from datapilot.core.errors import (
    ConfigurationError,
    ConflictError,
    DataObjectExpiredError,
    DataPilotError,
    ForbiddenError,
    NotFoundError,
)
from datapilot.core.security import PasswordCipher
from datapilot.data.duckdb_executor import DuckDbExecutor
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails.models import GuardedQueryResult, GuardrailContext
from datapilot.data.parquet_store import LocalParquetStore, ParquetStore
from datapilot.db.tables import normalize_psycopg_url
from datapilot.llm.chat import LlmConfig, LlmError, ModelRouter
from datapilot.llm.embedding import (
    EmbeddingClient,
    EmbeddingConfig,
    EmbeddingError,
    OpenAIEmbeddingClient,
)
from datapilot.memory.session_store import PgSessionStore
from datapilot.semantic.errors import ProposalConflictError, PublishError, YamlImportError
from datapilot.semantic.join_graph import JoinPathsResult
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import (
    AccessScope,
    BlockedAssetNotice,
    RetrievalResult,
    SemanticRetriever,
    TableExpandResult,
)
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore


@dataclass(slots=True)
class ApiServices:
    """Application-scoped stores and services shared by FastAPI, CLI, and evals."""

    settings: ApiSettings
    engine: AsyncEngine
    asset_store: SemanticAssetStore
    warehouse_store: WarehouseSyncStore
    proposal_store: SemanticProposalStore
    retriever: SemanticRetriever
    executor: SafeQueryExecutor
    embedder: EmbeddingClient | None = None
    llm_router: ModelRouter | None = None
    parquet_store: ParquetStore | None = None
    duckdb_executor: DuckDbExecutor | None = None
    session_store: PgSessionStore | None = None
    owns_engine: bool = True


logger = logging.getLogger(__name__)


def build_services(
    settings: ApiSettings | None = None,
    *,
    require_llm: bool = False,
    env: Mapping[str, str] | None = None,
) -> ApiServices:
    """Assemble shared stores, retriever, executor, embedder, and ModelRouter."""
    resolved_settings = settings if settings is not None else ApiSettings()
    effective_env = load_env_mapping(app_env=resolved_settings.env) if env is None else env

    # Validate all configuration before allocating network / DB resources to avoid leaks.
    cipher: PasswordCipher | None = None
    if resolved_settings.secret_keys and resolved_settings.secret_keys.strip():
        cipher = PasswordCipher(resolved_settings.secret_keys.split(","))

    emb_cfg = EmbeddingConfig.from_env(required=False, env=effective_env)
    llm_cfg = LlmConfig.from_env(required=require_llm, env=effective_env)

    engine = create_async_engine(normalize_psycopg_url(resolved_settings.database_url))
    embedder: EmbeddingClient | None = (
        OpenAIEmbeddingClient(emb_cfg) if emb_cfg is not None else None
    )
    llm_router = ModelRouter.from_config(llm_cfg) if llm_cfg is not None else None

    return ApiServices(
        settings=resolved_settings,
        engine=engine,
        asset_store=SemanticAssetStore(engine, embedder=embedder),
        warehouse_store=WarehouseSyncStore(engine, cipher=cipher),
        proposal_store=SemanticProposalStore(engine),
        retriever=SemanticRetriever(engine, embedder=embedder),
        executor=SafeQueryExecutor(),
        embedder=embedder,
        llm_router=llm_router,
        parquet_store=LocalParquetStore(
            resolved_settings.parquet_dir,
            ttl_hours=resolved_settings.parquet_ttl_hours,
        ),
        duckdb_executor=DuckDbExecutor(
            memory_limit=resolved_settings.duckdb_memory_limit,
            threads=resolved_settings.duckdb_threads,
            timeout_seconds=resolved_settings.duckdb_timeout_seconds,
        ),
        session_store=PgSessionStore(engine),
        owns_engine=True,
    )


async def close_services(services: ApiServices) -> None:
    """Gracefully release owned LLM, embedding, and PostgreSQL resources."""
    if not services.owns_engine:
        return
    try:
        if services.llm_router is not None:
            await services.llm_router.aclose()
    finally:
        try:
            if services.embedder is not None:
                await services.embedder.aclose()
        finally:
            await services.engine.dispose()


def resolve_domain_datasource_code(
    explicit_code: str | None,
    domain_datasources: list[str],
    domain_code: str,
) -> str:
    """Resolve a single target datasource code belonging to a published module."""
    if not domain_datasources:
        raise ValueError(f"模块 '{domain_code}' 下未绑定任何数据表，无法定位数据源")
    if explicit_code:
        if explicit_code not in domain_datasources:
            raise ValueError(
                f"数据源 '{explicit_code}' 不属于模块 '{domain_code}' 已发布数据源 "
                f"({', '.join(domain_datasources)})，已拒绝跨数据源执行"
            )
        return explicit_code
    if len(domain_datasources) == 1:
        return domain_datasources[0]
    raise ValueError(
        f"模块 '{domain_code}' 包含多个数据源 ({', '.join(domain_datasources)})，"
        "请显式指定 datasource_code"
    )


class ServiceAgentPorts:
    """Data-layer adapter implementing AgentPorts on top of ApiServices."""

    def __init__(self, services: ApiServices) -> None:
        self._services = services

    async def list_published_domains(self, access_scope: AccessScope) -> list[DomainSummary]:
        releases = await self._services.asset_store.list_active_releases()
        visible: list[DomainSummary] = []
        for snap in releases:
            tables = snap.package.tables
            if tables and not any(access_scope.allows_table(t.table_ref) for t in tables):
                continue
            dom = snap.package.domain
            visible.append(DomainSummary(code=dom.code, name=dom.name, description=dom.description))
        return visible

    async def retrieve_context(
        self,
        query: str,
        *,
        domain_code: str | None = None,
        access_scope: AccessScope,
    ) -> RetrievalResult:
        return await self._services.retriever.retrieve_context(
            query,
            domain_code=domain_code,
            access_scope=access_scope,
        )

    async def expand_table(
        self,
        domain_code: str,
        table_ref: str,
        *,
        access_scope: AccessScope,
    ) -> TableExpandResult:
        return await self._services.retriever.expand_table(
            domain_code,
            table_ref,
            access_scope=access_scope,
        )

    async def find_join_paths(
        self,
        domain_code: str,
        from_table: str,
        to_table: str,
        *,
        max_hops: int = 5,
        max_paths: int = 5,
        offset: int = 0,
        access_scope: AccessScope,
    ) -> JoinPathsResult:
        return await self._services.retriever.find_join_paths(
            domain_code,
            from_table,
            to_table,
            max_hops=max_hops,
            max_paths=max_paths,
            offset=offset,
            access_scope=access_scope,
        )

    async def run_warehouse_sql(
        self,
        sql: str,
        *,
        domain_code: str,
        datasource_code: str | None = None,
        context: GuardrailContext,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        if context.domain_code is not None and context.domain_code != domain_code:
            raise ValueError(
                f"当前视野上下文锁定模块 '{context.domain_code}' 与请求模块 '{domain_code}' 不一致"
            )
        snap = await self._services.asset_store.get_active_release(domain_code)
        if snap is None:
            raise NotFoundError(f"模块 '{domain_code}' 尚未发布生效版本")
        domain_datasources = sorted({tbl.datasource for tbl in snap.package.tables})
        ds_code = resolve_domain_datasource_code(datasource_code, domain_datasources, domain_code)

        # Preserve strict incremental Not-in-View whitelist narrowed to target module & datasource.
        domain_ds_refs = {tbl.table_ref for tbl in snap.package.tables if tbl.datasource == ds_code}
        allowed_refs = {ref for ref in context.tables if ref in domain_ds_refs}
        if len(allowed_refs) == len(context.tables):
            effective_ctx = context
        else:
            effective_ctx = GuardrailContext(
                access_scope=context.access_scope,
                domain_code=context.domain_code,
                tables={r: t for r, t in context.tables.items() if r in allowed_refs},
                allowed_columns_by_table={
                    r: cols
                    for r, cols in context.allowed_columns_by_table.items()
                    if r in allowed_refs
                },
                restricted_columns_by_table={
                    r: cols
                    for r, cols in context.restricted_columns_by_table.items()
                    if r in allowed_refs
                },
                joins={
                    k: j
                    for k, j in context.joins.items()
                    if j.left_table_ref in allowed_refs and j.right_table_ref in allowed_refs
                },
                metrics_by_code=context.metrics_by_code,
                value_anchors_by_col={
                    k: v for k, v in context.value_anchors_by_col.items() if k[0] in allowed_refs
                },
                watermarks={r: w for r, w in context.watermarks.items() if r in allowed_refs},
                blocked_tables=context.blocked_tables,
                blocked_columns=context.blocked_columns,
                reference_now=context.reference_now,
            )

        adapter, default_db = await self._services.warehouse_store.open_adapter(ds_code)
        return await self._services.executor.execute(
            sql,
            effective_ctx,
            adapter,
            max_rows=max_rows,
            database=default_db,
        )

    async def run_duckdb_sql(
        self,
        sql: str,
        *,
        session_id: str,
        available_objects: Mapping[str, DataObjectMeta],
        context: GuardrailContext,
        access_scope_hash: str,
        column_labels: Mapping[str, str] | None = None,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        if self._services.duckdb_executor is None or self._services.parquet_store is None:
            return GuardedQueryResult(
                status="execution_error",
                original_sql=sql,
                error_message="DuckDB 沙箱或 Parquet 存储尚未初始化",
            )
        tracked_refs = sorted(
            {
                ref
                for meta in available_objects.values()
                if meta.invalidated_at is None
                for ref in (*meta.referenced_tables, *meta.watermark_snapshot.keys())
            }
        )
        live_watermarks = await self.get_current_watermarks(tracked_refs) if tracked_refs else {}
        return await self._services.duckdb_executor.execute(
            sql,
            session_id=session_id,
            available_objects=available_objects,
            parquet_store=self._services.parquet_store,
            current_access_scope_hash=access_scope_hash,
            current_watermarks=live_watermarks,
            guardrail_context=context,
            column_labels=column_labels,
            max_rows=max_rows,
        )

    async def save_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[ColumnDisplayMeta],
    ) -> str | None:
        if self._services.parquet_store is None:
            return None
        return await asyncio.to_thread(
            self._services.parquet_store.write_rows,
            session_id,
            obj_id,
            rows,
            columns,
        )

    async def read_data_object_rows(
        self,
        session_id: str,
        obj_id: str,
    ) -> list[dict[str, Any]] | None:
        store = self._services.parquet_store
        if store is None:
            return None
        exists = await asyncio.to_thread(store.exists, session_id, obj_id)
        if not exists:
            return None
        return await asyncio.to_thread(store.read_rows, session_id, obj_id)

    async def delete_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
    ) -> bool:
        store = self._services.parquet_store
        if store is None:
            return False
        return await asyncio.to_thread(store.delete, session_id, obj_id)

    async def rebuild_guardrail_context(
        self,
        domain_code: str,
        visible_table_refs: Sequence[str],
        *,
        access_scope: AccessScope,
        reference_now: datetime | None = None,
    ) -> GuardrailContext:
        snap = await self._services.asset_store.get_active_release(domain_code)
        if snap is None:
            raise NotFoundError(f"模块 '{domain_code}' 尚未发布生效版本")
        table_refs = [tbl.table_ref for tbl in snap.package.tables]
        states = await self._services.warehouse_store.list_table_states(table_refs=table_refs)
        watermarks = {s.table_ref: s.watermark_date for s in states if s.watermark_date}
        drifts = await self._services.warehouse_store.list_drift_issues(
            domain_code=domain_code,
            include_resolved=False,
        )
        blocked = [
            BlockedAssetNotice(
                asset_type=d.asset_type,
                asset_key=d.asset_key,
                table_ref=d.table_ref,
                column_name=d.column_name,
                drift_kind=d.drift_kind,
                detail=d.detail,
            )
            for d in drifts
        ]
        return GuardrailContext.from_release_package(
            snap.package,
            access_scope=access_scope,
            visible_table_refs=visible_table_refs,
            watermarks=watermarks,
            blocked_assets=blocked,
            reference_now=reference_now,
        )

    async def get_current_watermarks(
        self,
        table_refs: Sequence[str],
    ) -> dict[str, str | None]:
        clean_refs = list(dict.fromkeys(table_refs))
        if not clean_refs:
            return {}
        states = await self._services.warehouse_store.list_table_states(table_refs=clean_refs)
        by_ref = {s.table_ref: s.watermark_date for s in states}
        return {ref: by_ref.get(ref) for ref in clean_refs}


def build_agent_runner(
    services: ApiServices,
    *,
    policy: FastPolicy | None = None,
    max_sql_rows: int | None = None,
    session_store: SessionStore | None = None,
) -> AgentRunner:
    """Create an AgentRunner wired to the shared ApiServices container."""
    if services.llm_router is None:
        raise ConfigurationError(
            "未配置对话大模型服务，请设置环境变量: "
            "DATAPILOT_LLM_BASE_URL, DATAPILOT_LLM_API_KEY, DATAPILOT_LLM_MODEL"
        )
    effective_max_rows = (
        max_sql_rows if max_sql_rows is not None else services.settings.max_query_rows
    )
    effective_store: SessionStore = (
        session_store
        if session_store is not None
        else (services.session_store or InMemorySessionStore())
    )
    return AgentRunner(
        router=services.llm_router,
        ports=ServiceAgentPorts(services),
        policy=policy,
        session_store=effective_store,
        max_sql_rows=effective_max_rows,
        parquet_ttl_hours=services.settings.parquet_ttl_hours,
    )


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


def resolve_agent_actor(
    x_actor: Annotated[str | None, Header(alias="X-Actor")] = None,
) -> str:
    """Resolve optional caller attribution header for Agent routes (defaults to 'default')."""
    if x_actor is None or not x_actor.strip():
        return "default"
    decoded = unquote(x_actor).strip()
    if not decoded:
        return "default"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="操作人署名 X-Actor 包含非法控制字符",
        )
    if len(decoded) > 64:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="操作人署名 X-Actor 长度不能超过 64 个字符",
        )
    return decoded


ServicesDep = Annotated[ApiServices, Depends(get_services)]
ActorDep = Annotated[str, Depends(require_actor)]
AgentActorDep = Annotated[str, Depends(resolve_agent_actor)]
OptionalActorHeader = Annotated[str | None, Header(alias="X-Actor")]


def register_exception_handlers(app: FastAPI) -> None:
    """Map HTTP, validation, domain, and unexpected errors into unified JSON envelopes."""

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        message, issues = format_http_exception_detail(exc.detail, exc.status_code)
        return error_response(
            exc.status_code,
            http_status_to_error_code(exc.status_code),
            message,
            issues=issues,
            request=request,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        issues = [
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
        ]
        return error_response(
            422,
            "VALIDATION_ERROR",
            "请求参数校验失败",
            issues=issues,
            request=request,
        )

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(request: Request, exc: NotFoundError) -> JSONResponse:
        return error_response(404, "NOT_FOUND", str(exc), request=request)

    @app.exception_handler(ForbiddenError)
    async def _handle_forbidden(request: Request, exc: ForbiddenError) -> JSONResponse:
        return error_response(403, "FORBIDDEN", str(exc), request=request)

    @app.exception_handler(ConflictError)
    async def _handle_session_conflict(request: Request, exc: ConflictError) -> JSONResponse:
        return error_response(409, "CONFLICT", str(exc), request=request)

    @app.exception_handler(DataObjectExpiredError)
    async def _handle_data_object_expired(
        request: Request,
        exc: DataObjectExpiredError,
    ) -> JSONResponse:
        return error_response(410, "DATA_OBJECT_EXPIRED", str(exc), request=request)

    @app.exception_handler(ProposalConflictError)
    async def _handle_conflict(request: Request, exc: ProposalConflictError) -> JSONResponse:
        return error_response(409, "CONFLICT", str(exc), request=request)

    @app.exception_handler(PublishError)
    async def _handle_publish_error(request: Request, exc: PublishError) -> JSONResponse:
        return error_response(
            422,
            "PUBLISH_ERROR",
            str(exc),
            issues=list(exc.issues),
            request=request,
        )

    @app.exception_handler(YamlImportError)
    async def _handle_yaml_error(request: Request, exc: YamlImportError) -> JSONResponse:
        return error_response(
            422,
            "YAML_IMPORT_ERROR",
            str(exc),
            issues=list(exc.issues),
            request=request,
        )

    @app.exception_handler(ConfigurationError)
    async def _handle_config_error(request: Request, exc: ConfigurationError) -> JSONResponse:
        return error_response(503, "SERVICE_UNAVAILABLE", str(exc), request=request)

    @app.exception_handler(EmbeddingError)
    async def _handle_embedding_error(request: Request, exc: EmbeddingError) -> JSONResponse:
        return error_response(502, "UPSTREAM_EMBEDDING_ERROR", str(exc), request=request)

    @app.exception_handler(LlmError)
    async def _handle_llm_error(request: Request, exc: LlmError) -> JSONResponse:
        return error_response(502, "UPSTREAM_LLM_ERROR", str(exc), request=request)

    @app.exception_handler(DataPilotError)
    async def _handle_datapilot_error(request: Request, exc: DataPilotError) -> JSONResponse:
        return error_response(400, "BAD_REQUEST", str(exc), request=request)

    @app.exception_handler(ValidationError)
    async def _handle_pydantic_error(request: Request, exc: ValidationError) -> JSONResponse:
        issues = [
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
        ]
        return error_response(
            422,
            "VALIDATION_ERROR",
            "数据校验失败",
            issues=issues,
            request=request,
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
        return error_response(400, "BAD_REQUEST", str(exc), request=request)

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, _exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API exception (request_id=%s)", get_request_id(request))
        return error_response(
            500,
            "INTERNAL_ERROR",
            "服务器内部错误，请稍后重试",
            request=request,
        )
