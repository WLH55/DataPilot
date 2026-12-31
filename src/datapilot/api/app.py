"""FastAPI application factory for DataPilot semantic governance."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from datapilot.api.deps import (
    ApiServices,
    build_services,
    close_services,
    register_exception_handlers,
)
from datapilot.api.responses import (
    REQUEST_ID_HEADER,
    ApiResponse,
    RequestIdMiddleware,
    ok,
)
from datapilot.api.routes import agent, assets, datasources, playground, proposals, releases
from datapilot.api.scheduler import BackgroundPatrolScheduler
from datapilot.api.schemas import HealthResponse
from datapilot.api.settings import ApiSettings
from datapilot.observability import LoggingConfig, configure_logging, get_logger

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

logger = get_logger(__name__)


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
    configure_logging(
        LoggingConfig(
            env=resolved_settings.env,
            level=resolved_settings.log_level,
            log_dir=resolved_settings.resolve_log_dir(),
            log_format=resolved_settings.log_format,
            max_bytes=resolved_settings.log_max_bytes,
            retention_days=resolved_settings.log_retention_days,
        )
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_services = services if services is not None else build_services(resolved_settings)
        app.state.services = active_services
        logger.info(
            "app.startup",
            env=resolved_settings.env,
            auth_mode=_resolve_auth_mode(resolved_settings),
            log_dir=resolved_settings.resolve_log_dir(),
            patrol_interval_minutes=active_services.settings.drift_patrol_interval_minutes,
        )
        if active_services.parquet_store is not None:
            try:
                await asyncio.to_thread(active_services.parquet_store.sweep_expired)
            except OSError as exc:
                logger.warning("parquet.startup_sweep_failed", error=str(exc))
        scheduler = BackgroundPatrolScheduler(
            engine=active_services.engine,
            warehouse_store=active_services.warehouse_store,
            asset_store=active_services.asset_store,
            interval_minutes=active_services.settings.drift_patrol_interval_minutes,
            parquet_store=active_services.parquet_store,
        )
        app.state.scheduler = scheduler
        scheduler.start()
        try:
            yield
        finally:
            try:
                await scheduler.stop()
            finally:
                await close_services(active_services)
                logger.info("app.shutdown")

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
            expose_headers=[REQUEST_ID_HEADER],
        )

    app.add_middleware(RequestIdMiddleware)

    register_exception_handlers(app)

    @app.get("/api/v1/health", response_model=ApiResponse[HealthResponse], tags=["health"])
    async def health() -> ApiResponse[HealthResponse]:
        return ok(
            HealthResponse(
                status="ok",
                env=resolved_settings.env,
                auth_mode=_resolve_auth_mode(resolved_settings),
                patrol_interval_minutes=resolved_settings.drift_patrol_interval_minutes,
            )
        )

    app.include_router(datasources.router)
    app.include_router(assets.router)
    app.include_router(releases.router)
    app.include_router(proposals.router)
    app.include_router(playground.router)
    app.include_router(agent.router)

    return app
