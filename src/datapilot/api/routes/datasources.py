"""Datasource, preview-first table sync, watermark, and schema drift routes."""

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from datapilot.api.deps import (
    ActorDep,
    OptionalActorHeader,
    ServicesDep,
    require_actor,
    require_admin_auth,
)
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    DatasourceUpsertRequest,
    DriftPatrolRequest,
    TableSyncRequest,
    WatermarkRefreshRequest,
    serialize_value,
)
from datapilot.core.errors import ConfigurationError, NotFoundError
from datapilot.semantic.warehouse_store import DatasourceInput

router = APIRouter(
    prefix="/api/v1/semantic",
    tags=["datasources"],
    dependencies=[Depends(require_admin_auth)],
)


@router.get("/datasources")
async def list_datasources(
    services: ServicesDep,
    include_disabled: bool = True,
) -> ApiResponse[list[dict[str, Any]]]:
    items = await services.warehouse_store.list_datasources(include_disabled=include_disabled)
    return ok([serialize_value(item) for item in items])


@router.get("/datasources/{code}")
async def get_datasource(
    code: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    item = await services.warehouse_store.get_datasource(code, include_disabled=True)
    if item is None:
        raise NotFoundError(f"数据源 '{code}' 不存在")
    return ok(serialize_value(item))


@router.post("/datasources")
async def upsert_datasource(
    body: DatasourceUpsertRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    keep_existing_pw = body.password is None
    payload = DatasourceInput(
        code=body.code,
        name=body.name,
        engine=body.engine,
        host=body.host,
        port=body.port,
        database_name=body.database_name,
        username=body.username,
        password="" if body.password is None else body.password,
        options=body.options,
    )
    stored = await services.warehouse_store.upsert_datasource(
        payload,
        actor=actor,
        keep_existing_password=keep_existing_pw,
    )
    return ok(serialize_value(stored))


@router.post("/datasources/{code}/disable")
async def disable_datasource(
    code: str,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    stored = await services.warehouse_store.disable_datasource(code, actor=actor)
    return ok(serialize_value(stored))


@router.post("/datasources/{code}/enable")
async def enable_datasource(
    code: str,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    stored = await services.warehouse_store.enable_datasource(code, actor=actor)
    return ok(serialize_value(stored))


@router.post("/datasources/{code}/test")
async def test_datasource_connection(
    code: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    started = time.monotonic()
    try:
        adapter, default_db = await services.warehouse_store.open_adapter(code)
        rows = await adapter.fetch_rows("SELECT 1 AS ok", max_rows=1, database=default_db)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ok(
            {
                "ok": True,
                "code": code,
                "engine": adapter.engine_type,
                "database_name": default_db,
                "elapsed_ms": elapsed_ms,
                "message": f"连接成功 ({adapter.engine_type} / {default_db}，返回 {len(rows)} 行)",
            }
        )
    except (NotFoundError, ConfigurationError):
        raise
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ok(
            {
                "ok": False,
                "code": code,
                "engine": None,
                "database_name": None,
                "elapsed_ms": elapsed_ms,
                "message": f"连接失败: {exc}",
            }
        )


@router.post("/datasources/{code}/sync")
async def sync_datasource_tables(
    code: str,
    body: TableSyncRequest,
    services: ServicesDep,
    x_actor: OptionalActorHeader = None,
) -> ApiResponse[dict[str, Any]]:
    actor = None if body.preview else await require_actor(x_actor)
    plan = await services.warehouse_store.sync_tables(
        code,
        database=body.database,
        tables=body.tables,
        prefixes=body.prefixes,
        all_tables=body.all_tables,
        actor=actor,
        dry_run=body.preview,
    )
    return ok(
        {
            "preview": body.preview,
            "datasource_code": plan.datasource_code,
            "database_name": plan.database_name,
            "table_count": len(plan.tables),
            "created_table_count": len(plan.created_tables),
            "created_column_count": len(plan.created_columns),
            "columns_to_disable_count": len(plan.columns_to_disable),
            "tables": [serialize_value(item) for item in plan.tables],
        }
    )


@router.get("/table-states")
async def list_table_states(
    services: ServicesDep,
    table_ref: Annotated[list[str] | None, Query()] = None,
) -> ApiResponse[list[dict[str, Any]]]:
    states = await services.warehouse_store.list_table_states(table_refs=table_ref)
    return ok([serialize_value(item) for item in states])


@router.post("/watermarks/refresh")
async def refresh_watermarks(
    body: WatermarkRefreshRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    items = await services.warehouse_store.refresh_watermarks(
        domain_code=body.domain_code,
        table_refs=body.table_refs,
    )
    return ok(
        {
            "count": len(items),
            "items": [serialize_value(item) for item in items],
        }
    )


@router.post("/drift/patrol")
async def run_drift_patrol(
    body: DriftPatrolRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    report = await services.warehouse_store.patrol_schema_drift(
        datasource_code=body.datasource_code,
        table_refs=body.table_refs,
    )
    return ok(serialize_value(report))


@router.get("/drift/issues")
async def list_drift_issues(
    services: ServicesDep,
    domain_code: str | None = None,
    include_resolved: bool = False,
) -> ApiResponse[list[dict[str, Any]]]:
    items = await services.warehouse_store.list_drift_issues(
        domain_code=domain_code,
        include_resolved=include_resolved,
    )
    return ok([serialize_value(item) for item in items])
