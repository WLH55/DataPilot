"""FastAPI application factory for DataPilot semantic governance."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.api.deps import ApiServices, register_exception_handlers
from datapilot.api.routes import assets, datasources, playground, proposals, releases
from datapilot.api.scheduler import BackgroundPatrolScheduler
from datapilot.api.schemas import HealthResponse
from datapilot.api.settings import ApiSettings
from datapilot.core.security import PasswordCipher
from datapilot.data.executor import SafeQueryExecutor
from datapilot.db.tables import normalize_psycopg_url
from datapilot.llm.embedding import EmbeddingClient, EmbeddingConfig, OpenAIEmbeddingClient
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import SemanticRetriever
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _build_default_services(settings: ApiSettings) -> ApiServices:
    engine = create_async_engine(normalize_psycopg_url(settings.database_url))
    cipher: PasswordCipher | None = None
    if settings.secret_keys and settings.secret_keys.strip():
        cipher = PasswordCipher(settings.secret_keys.split(","))

    embedder: EmbeddingClient | None = None
    emb_cfg = EmbeddingConfig.from_env(required=False)
    if emb_cfg is not None:
        embedder = OpenAIEmbeddingClient(emb_cfg)

    return ApiServices(
        settings=settings,
        engine=engine,
        asset_store=SemanticAssetStore(engine, embedder=embedder),
        warehouse_store=WarehouseSyncStore(engine, cipher=cipher),
        proposal_store=SemanticProposalStore(engine),
        retriever=SemanticRetriever(engine, embedder=embedder),
        executor=SafeQueryExecutor(),
        embedder=embedder,
        owns_engine=True,
    )


def _resolve_auth_mode(settings: ApiSettings) -> Literal["token", "dev_anonymous", "unconfigured"]:
    if settings.admin_token and settings.admin_token.strip():
        return "token"
    if settings.dev_allow_anonymous:
        return "dev_anonymous"
    return "unconfigured"


def create_app(
    settings: ApiSettings | None = None,
    *,
    services: ApiServices | None = None,
) -> FastAPI:
    """Create and configure the DataPilot semantic governance FastAPI application."""
    resolved_settings = (
        services.settings
        if services is not None
        else (settings if settings is not None else ApiSettings())
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_services = (
            services if services is not None else _build_default_services(resolved_settings)
        )
        app.state.services = active_services
        scheduler = BackgroundPatrolScheduler(
            engine=active_services.engine,
            warehouse_store=active_services.warehouse_store,
            asset_store=active_services.asset_store,
            interval_minutes=active_services.settings.drift_patrol_interval_minutes,
        )
        app.state.scheduler = scheduler
        scheduler.start()
        try:
            yield
        finally:
            try:
                await scheduler.stop()
            finally:
                try:
                    if active_services.owns_engine and active_services.embedder is not None:
                        await active_services.embedder.aclose()
                finally:
                    if active_services.owns_engine:
                        await active_services.engine.dispose()

    app = FastAPI(
        title="DataPilot Semantic Governance API",
        version="0.1.0",
        lifespan=lifespan,
    )

    # Pre-attach injected services so ASGI test clients without lifespan also work seamlessly.
    if services is not None:
        app.state.services = services

    if resolved_settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved_settings.cors_origins),
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    register_exception_handlers(app)

    @app.get("/api/v1/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            auth_mode=_resolve_auth_mode(resolved_settings),
            patrol_interval_minutes=resolved_settings.drift_patrol_interval_minutes,
        )

    app.include_router(datasources.router)
    app.include_router(assets.router)
    app.include_router(releases.router)
    app.include_router(proposals.router)
    app.include_router(playground.router)

    return app
