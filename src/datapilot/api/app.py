"""FastAPI application factory, lifecycle wiring, health endpoint, and global error handlers."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from datapilot.agent import AgentOrchestrator, ToolRuntimeDeps
from datapilot.api.auth import LocalPasswordAuthProvider
from datapilot.api.bootstrap import (
    bootstrap_initial_admin,
    ensure_default_roles,
)
from datapilot.api.config import ApiSettings
from datapilot.api.deps import WorkbenchRuntime
from datapilot.api.routes_admin import router as admin_router
from datapilot.api.routes_auth import router as auth_router
from datapilot.api.routes_chat import router as chat_router
from datapilot.api.routes_datasources import router as datasources_router
from datapilot.api.routes_departments import router as departments_router
from datapilot.api.routes_models import router as models_router
from datapilot.api.routes_semantic import router as semantic_router
from datapilot.api.routes_workbench import router as workbench_router
from datapilot.api.runtime_reload import RuntimeReloader, build_adapter_for_record
from datapilot.api.store import DemoAccountHint, WorkbenchStore
from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.security import CoreSettings, CredentialCipher
from datapilot.data import (
    DataExecutor,
    ParquetStore,
    WarehouseAdapter,
)
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceRepository,
    LlmConfigRepository,
    PostgresCheckpointerManager,
)
from datapilot.llm import LlmRouter, LlmSettings
from datapilot.memory import LineageManager, PreferenceManager
from datapilot.observability import AuditStore
from datapilot.semantic import SemanticRetriever, SemanticStore, SkillRegistry

_LOGGER = logging.getLogger(__name__)
_SKILLS_ROOT = Path(__file__).resolve().parents[3] / "skills"

_FAIL_CLOSED_400_CODES = frozenset(
    {
        "INVALID_OR_EXPIRED_INVITATION",
        "INVALID_PREFERENCE_KEY",
        "INVALID_RESUME_PAYLOAD",
        "INVALID_SESSION_ID",
        "LAST_DEPARTMENT_OWNER",
        "NO_PENDING_INTERRUPT",
        "SECRET_KEY_NOT_CONFIGURED",
        "SYSTEM_ROLE_PROTECTED",
    }
)
_RECOVERABLE_404_CODES = frozenset(
    {
        "DATASOURCE_NOT_FOUND",
        "DEPARTMENT_MEMBER_NOT_FOUND",
        "DEPARTMENT_NOT_FOUND",
        "INVITATION_NOT_FOUND",
        "PREFERENCE_NOT_FOUND",
        "ROLE_NOT_FOUND",
        "SEMANTIC_TABLE_NOT_FOUND",
        "USER_NOT_FOUND",
    }
)
_KNOWN_DEV_DEMO_HINTS: tuple[tuple[str, str, str], ...] = (
    ("admin@datapilot.local", "管理员 · 全量权限", "全量表/行权限 + 管理后台"),
    ("growth_us@datapilot.local", "增长投放分析师", "仅限 US 国家数据（RLS: country = 'US'）"),
    (
        "growth_eu@datapilot.local",
        "增长投放分析师",
        "仅限 UK/DE 国家数据（RLS: country IN ('DE','UK')）",
    ),
    ("pending@datapilot.local", "待审批账号", "零权限（等待管理员审批开通）"),
)
_DEV_HINT_PROMPT = "请使用本地开发环境启动时配置的演示口令（DATAPILOT_DEMO_PASSWORD）"


def _status_for_datapilot_error(exc: DataPilotError) -> int:
    if isinstance(exc, FailClosedError):
        if exc.code in {
            "DATASOURCE_NAME_EXISTS",
            "DEPARTMENT_KEY_EXISTS",
            "EMAIL_ALREADY_EXISTS",
            "SETUP_ALREADY_COMPLETED",
        }:
            return status.HTTP_409_CONFLICT
        if exc.code in _FAIL_CLOSED_400_CODES:
            return status.HTTP_400_BAD_REQUEST
        return status.HTTP_403_FORBIDDEN
    if isinstance(exc, RecoverableToolError):
        if exc.code in _RECOVERABLE_404_CODES:
            return status.HTTP_404_NOT_FOUND
        return status.HTTP_422_UNPROCESSABLE_CONTENT
    if isinstance(exc, RetryableTransientError):
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return status.HTTP_500_INTERNAL_SERVER_ERROR


async def _datapilot_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, DataPilotError):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "detail": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "服务器内部错误，请稍后重试。",
                }
            },
        )
    return JSONResponse(
        status_code=_status_for_datapilot_error(exc),
        content={
            "detail": {
                "code": exc.code,
                "message": exc.message,
            }
        },
    )


async def _load_active_adapters(
    db_pool: DatabasePool,
) -> tuple[
    dict[str, WarehouseAdapter],
    str,
    CredentialCipher | None,
    DatasourceRepository | None,
]:
    adapters: dict[str, WarehouseAdapter] = {}
    default_ds_id = "default"
    try:
        core_settings = CoreSettings()  # type: ignore[call-arg]
    except ValidationError:
        _LOGGER.warning(
            "DATAPILOT_SECRET_KEYS is not configured; starting without active warehouse adapters."
        )
        return adapters, default_ds_id, None, None

    cipher = core_settings.build_cipher()
    ds_repo = DatasourceRepository(db_pool.engine, cipher)
    records = await ds_repo.list_all(active_only=True)
    for rec in records:
        adapters[rec.id] = build_adapter_for_record(rec, cipher)
    if records:
        default_ds_id = records[0].id
    return adapters, default_ds_id, cipher, ds_repo


async def _load_existing_demo_hints(
    store: WorkbenchStore, settings: ApiSettings
) -> tuple[DemoAccountHint, ...]:
    if not (settings.dev_mode_enabled and settings.enable_dev_demo_hints):
        return ()
    hints: list[DemoAccountHint] = []
    for email, role_label, scope_summary in _KNOWN_DEV_DEMO_HINTS:
        user = await store.get_user_by_email(email)
        if user is not None:
            hints.append(
                DemoAccountHint(
                    email=user.email,
                    display_name=user.display_name,
                    role_label=role_label,
                    scope_summary=scope_summary,
                    password_hint=_DEV_HINT_PROMPT,
                )
            )
    return tuple(hints)


def create_app(
    *,
    runtime: WorkbenchRuntime | None = None,
    settings: ApiSettings | None = None,
) -> FastAPI:
    """Create the DataPilot FastAPI workbench application (supports DI for tests & uvicorn)."""
    resolved_settings = settings or (runtime.settings if runtime is not None else ApiSettings())

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        if runtime is not None:
            app.state.runtime = runtime
            yield
            return

        db_settings = DatabaseSettings()
        db_pool = DatabasePool(db_settings)
        checkpointer_mgr = PostgresCheckpointerManager(db_settings)
        env_llm_settings = LlmSettings()
        llm_router = LlmRouter(env_llm_settings)
        try:
            await checkpointer_mgr.open()
            parquet_store = ParquetStore(Path(resolved_settings.parquet_dir))
            lineage_manager = LineageManager(db_pool.engine)
            preference_manager = PreferenceManager(db_pool.engine)
            audit_store = AuditStore(db_pool.engine)
            semantic_store = SemanticStore(db_pool.engine)
            skill_registry = SkillRegistry(_SKILLS_ROOT, engine=db_pool.engine)
            adapters, default_ds_id, cipher, datasource_repo = await _load_active_adapters(db_pool)
            llm_config_repo = LlmConfigRepository(db_pool.engine, cipher)
            try:
                effective_llm_settings = await llm_config_repo.build_effective_settings(
                    env_llm_settings
                )
                await llm_router.reload_settings(effective_llm_settings)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Skipping DB LLM model overrides during startup: %s", exc)
            retriever = SemanticRetriever(db_pool.engine, embedder=llm_router)
            data_executor = DataExecutor(parquet_store)
            tool_deps = ToolRuntimeDeps(
                llm_router=llm_router,
                retriever=retriever,
                data_executor=data_executor,
                adapters=adapters,
                semantic_store=semantic_store,
                skill_registry=skill_registry,
                lineage_manager=lineage_manager,
                preference_manager=preference_manager,
                audit_store=audit_store,
                default_datasource_id=default_ds_id,
            )
            runtime_reloader = RuntimeReloader(
                adapters=adapters,
                tool_deps=tool_deps,
                datasource_repo=datasource_repo,
                cipher=cipher,
                llm_config_repo=llm_config_repo,
                llm_router=llm_router,
                env_llm_settings=env_llm_settings,
            )
            orchestrator = AgentOrchestrator(tool_deps, checkpointer=checkpointer_mgr.saver)
            store = WorkbenchStore(
                db_pool.engine,
                parquet_store=parquet_store,
                lineage_manager=lineage_manager,
                max_snapshot_rows=resolved_settings.max_snapshot_rows,
                max_snapshot_cell_chars=resolved_settings.max_snapshot_cell_chars,
            )
            await ensure_default_roles(store)
            await bootstrap_initial_admin(store, resolved_settings)
            demo_hints = await _load_existing_demo_hints(store, resolved_settings)
            app.state.runtime = WorkbenchRuntime(
                settings=resolved_settings,
                store=store,
                auth_provider=LocalPasswordAuthProvider(store),
                orchestrator=orchestrator,
                preference_manager=preference_manager,
                lineage_manager=lineage_manager,
                audit_store=audit_store,
                semantic_store=semantic_store,
                parquet_store=parquet_store,
                demo_hints=demo_hints,
                datasource_repo=datasource_repo,
                llm_config_repo=llm_config_repo,
                llm_router=llm_router,
                env_llm_settings=env_llm_settings,
                runtime_reloader=runtime_reloader,
                cipher=cipher,
                adapters=adapters,
            )
            yield
        finally:
            try:
                await llm_router.aclose()
            finally:
                try:
                    await checkpointer_mgr.close()
                finally:
                    await db_pool.dispose()

    app = FastAPI(
        title="DataPilot API",
        version="0.1.0",
        lifespan=_lifespan,
    )
    if runtime is not None:
        app.state.runtime = runtime

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(resolved_settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Accept", resolved_settings.csrf_header_name],
    )
    app.add_exception_handler(DataPilotError, _datapilot_error_handler)

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "datapilot-api",
            "env": resolved_settings.app_env,
        }

    app.include_router(auth_router)
    app.include_router(departments_router)
    app.include_router(chat_router)
    app.include_router(workbench_router)
    app.include_router(admin_router)
    app.include_router(datasources_router)
    app.include_router(models_router)
    app.include_router(semantic_router)
    return app


__all__ = ["create_app"]
