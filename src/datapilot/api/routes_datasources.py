"""Super-admin warehouse datasource CRUD, read-only connectivity probe, and adapter hot reload."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_admin_user,
    require_csrf,
)
from datapilot.api.runtime_reload import build_adapter_for_record
from datapilot.core.errors import DataPilotError, FailClosedError
from datapilot.db.datasources import (
    DatasourceCreate,
    DatasourceDialect,
    DatasourceRecord,
    DatasourceRepository,
)

router = APIRouter(
    prefix="/api/v1/admin/datasources",
    tags=["admin-datasources"],
    dependencies=[Depends(require_admin_user)],
)


class DatasourceUpsertRequest(BaseModel):
    """Create/update payload for Doris or MySQL warehouse datasources."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    dialect: DatasourceDialect
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    username: str = Field(min_length=1, max_length=120)
    password: str | None = Field(default=None, max_length=512)
    database: str = Field(min_length=1, max_length=120)
    connect_timeout_sec: int = Field(default=10, ge=1, le=120)
    query_timeout_sec: int = Field(default=30, ge=1, le=300)
    exec_mem_limit_bytes: int = Field(default=2_147_483_648, ge=1)
    workload_group: str | None = Field(default=None, max_length=120)
    max_partitions: int = Field(default=90, ge=1, le=3650)
    max_full_scan_rows: int = Field(default=500_000, ge=1)
    is_active: bool = True


class DatasourceItemResponse(BaseModel):
    """Public datasource metadata strictly omitting plaintext and ciphertext passwords."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    dialect: DatasourceDialect
    host: str
    port: int
    username: str
    database: str
    has_password: bool = True
    connect_timeout_sec: int
    query_timeout_sec: int
    exec_mem_limit_bytes: int
    workload_group: str | None = None
    max_partitions: int
    max_full_scan_rows: int
    is_active: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DatasourceProbeResponse(BaseModel):
    """Read-only warehouse connectivity probe result with redacted error messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    dialect: DatasourceDialect
    latency_ms: float
    table_count: int | None = None
    message: str


def _require_datasource_repo(runtime: WorkbenchRuntime) -> DatasourceRepository:
    if runtime.datasource_repo is None or runtime.cipher is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SECRET_KEY_NOT_CONFIGURED",
                "message": "请先配置 DATAPILOT_SECRET_KEYS 以启用加密数据源管理。",
            },
        )
    return runtime.datasource_repo


def _serialize_datasource(rec: DatasourceRecord) -> DatasourceItemResponse:
    return DatasourceItemResponse(
        id=rec.id,
        name=rec.name,
        dialect=rec.dialect,
        host=rec.host,
        port=rec.port,
        username=rec.username,
        database=rec.database,
        has_password=bool(rec.encrypted_password),
        connect_timeout_sec=rec.connect_timeout_sec,
        query_timeout_sec=rec.query_timeout_sec,
        exec_mem_limit_bytes=rec.exec_mem_limit_bytes,
        workload_group=rec.workload_group,
        max_partitions=rec.max_partitions,
        max_full_scan_rows=rec.max_full_scan_rows,
        is_active=rec.is_active,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


def _redact_probe_error(raw: str, secret: str) -> str:
    cleaned = raw
    if secret:
        cleaned = cleaned.replace(secret, "***")
    return cleaned[:400]


async def _probe_record(
    record: DatasourceRecord,
    runtime: WorkbenchRuntime,
    *,
    raw_password_for_redaction: str = "",
) -> DatasourceProbeResponse:
    if runtime.cipher is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SECRET_KEY_NOT_CONFIGURED",
                "message": "数据源加密密钥未配置，无法执行连通测试。",
            },
        )
    adapter = build_adapter_for_record(record, runtime.cipher)
    start = time.perf_counter()
    try:
        await adapter.execute_query("SELECT 1 AS ok")
        tables_res = await adapter.execute_query(
            "SELECT COUNT(*) AS table_count FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = DATABASE()",
            max_rows=1,
        )
        raw_cnt = tables_res.rows[0].get("table_count", 0) if tables_res.rows else 0
        table_count = int(raw_cnt or 0)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return DatasourceProbeResponse(
            ok=True,
            dialect=record.dialect,
            latency_ms=latency_ms,
            table_count=table_count,
            message=f"连接成功，检测到 {table_count} 张表。",
        )
    except (DataPilotError, Exception) as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        msg = _redact_probe_error(str(exc), raw_password_for_redaction)
        return DatasourceProbeResponse(
            ok=False,
            dialect=record.dialect,
            latency_ms=latency_ms,
            table_count=None,
            message=f"连接失败：{msg}",
        )


@router.get("", response_model=list[DatasourceItemResponse])
async def list_datasources(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[DatasourceItemResponse]:
    """List all configured Doris/MySQL datasources (active and inactive, passwords excluded)."""
    repo = _require_datasource_repo(runtime)
    records = await repo.list_all(active_only=False)
    return [_serialize_datasource(rec) for rec in records]


@router.post(
    "",
    response_model=DatasourceItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_datasource(
    body: DatasourceUpsertRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DatasourceItemResponse:
    """Create a new encrypted warehouse datasource and hot-reload active adapters."""
    repo = _require_datasource_repo(runtime)
    existing = await repo.get_by_name(body.name.strip())
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DATASOURCE_NAME_EXISTS",
                "message": f"数据源名称 '{body.name.strip()}' 已存在。",
            },
        )
    payload = DatasourceCreate(
        name=body.name,
        dialect=body.dialect,
        host=body.host,
        port=body.port,
        username=body.username,
        password=SecretStr(body.password or ""),
        database=body.database,
        connect_timeout_sec=body.connect_timeout_sec,
        query_timeout_sec=body.query_timeout_sec,
        exec_mem_limit_bytes=body.exec_mem_limit_bytes,
        workload_group=body.workload_group,
        max_partitions=body.max_partitions,
        max_full_scan_rows=body.max_full_scan_rows,
        is_active=body.is_active,
    )
    saved = await repo.save(payload)
    if runtime.runtime_reloader is not None:
        await runtime.runtime_reloader.reload_datasources()
    return _serialize_datasource(saved)


@router.put(
    "/{datasource_id}",
    response_model=DatasourceItemResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_datasource(
    datasource_id: str,
    body: DatasourceUpsertRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DatasourceItemResponse:
    """Update a datasource by ID (omitting password preserves stored ciphertext) and hot-reload."""
    repo = _require_datasource_repo(runtime)
    preserve_password = body.password is None
    payload = DatasourceCreate(
        id=datasource_id,
        name=body.name,
        dialect=body.dialect,
        host=body.host,
        port=body.port,
        username=body.username,
        password=SecretStr(body.password or ""),
        database=body.database,
        connect_timeout_sec=body.connect_timeout_sec,
        query_timeout_sec=body.query_timeout_sec,
        exec_mem_limit_bytes=body.exec_mem_limit_bytes,
        workload_group=body.workload_group,
        max_partitions=body.max_partitions,
        max_full_scan_rows=body.max_full_scan_rows,
        is_active=body.is_active,
    )
    try:
        updated = await repo.update_by_id(
            datasource_id, payload, preserve_password=preserve_password
        )
    except FailClosedError as exc:
        if exc.code == "DATASOURCE_NAME_EXISTS":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": exc.code, "message": f"数据源名称 '{body.name}' 已被占用。"},
            ) from None
        raise
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "DATASOURCE_NOT_FOUND",
                "message": f"数据源 '{datasource_id}' 不存在。",
            },
        )
    if runtime.runtime_reloader is not None:
        await runtime.runtime_reloader.reload_datasources()
    return _serialize_datasource(updated)


@router.delete(
    "/{datasource_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_datasource(
    datasource_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a datasource and evict its adapter from active runtime immediately."""
    repo = _require_datasource_repo(runtime)
    deleted = await repo.delete(datasource_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "DATASOURCE_NOT_FOUND",
                "message": f"数据源 '{datasource_id}' 不存在。",
            },
        )
    if runtime.runtime_reloader is not None:
        await runtime.runtime_reloader.reload_datasources()
    return {"status": "ok"}


@router.post(
    "/test",
    response_model=DatasourceProbeResponse,
    dependencies=[Depends(require_csrf)],
)
async def test_unsaved_datasource(
    body: DatasourceUpsertRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DatasourceProbeResponse:
    """Probe an unsaved datasource form payload read-only without persisting credentials."""
    _require_datasource_repo(runtime)
    if runtime.cipher is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SECRET_KEY_NOT_CONFIGURED",
                "message": "数据源加密密钥未配置。",
            },
        )
    raw_pw = body.password or ""
    probe_rec = DatasourceRecord(
        id="probe",
        name=body.name,
        dialect=body.dialect,
        host=body.host,
        port=body.port,
        username=body.username,
        encrypted_password=runtime.cipher.encrypt(raw_pw),
        database=body.database,
        connect_timeout_sec=min(body.connect_timeout_sec, 10),
        query_timeout_sec=min(body.query_timeout_sec, 15),
        exec_mem_limit_bytes=body.exec_mem_limit_bytes,
        workload_group=body.workload_group,
        max_partitions=body.max_partitions,
        max_full_scan_rows=body.max_full_scan_rows,
        is_active=True,
    )
    return await _probe_record(probe_rec, runtime, raw_password_for_redaction=raw_pw)


@router.post(
    "/{datasource_id}/test",
    response_model=DatasourceProbeResponse,
    dependencies=[Depends(require_csrf)],
)
async def test_saved_datasource(
    datasource_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DatasourceProbeResponse:
    """Probe a persisted datasource read-only using its stored encrypted credentials."""
    repo = _require_datasource_repo(runtime)
    rec = await repo.get_by_id(datasource_id)
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "DATASOURCE_NOT_FOUND",
                "message": f"数据源 '{datasource_id}' 不存在。",
            },
        )
    if runtime.cipher is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SECRET_KEY_NOT_CONFIGURED",
                "message": "数据源加密密钥未配置。",
            },
        )
    raw_pw = runtime.cipher.decrypt(rec.encrypted_password)
    return await _probe_record(rec, runtime, raw_password_for_redaction=raw_pw)


__all__ = [
    "DatasourceItemResponse",
    "DatasourceProbeResponse",
    "DatasourceUpsertRequest",
    "router",
]
