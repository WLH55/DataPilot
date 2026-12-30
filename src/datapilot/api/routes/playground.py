"""Retrieval and guarded SQL execution playground routes (strictly SafeQueryExecutor)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from datapilot.api.deps import ServicesDep, require_admin_auth
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    PlaygroundExpandTableRequest,
    PlaygroundJoinPathsRequest,
    PlaygroundRetrieveRequest,
    PlaygroundSqlRequest,
    serialize_value,
)
from datapilot.core.errors import NotFoundError
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.semantic.retriever import AccessScope, BlockedAssetNotice

router = APIRouter(
    prefix="/api/v1/semantic/playground",
    tags=["playground"],
    dependencies=[Depends(require_admin_auth)],
)


def _normalize_rls_filters(raw: dict[str, list[str]]) -> dict[str, tuple[str, ...]]:
    merged: dict[str, list[str]] = {}
    for dim, vals in raw.items():
        clean_dim = dim.strip().casefold()
        if not clean_dim:
            continue
        cleaned_vals = [v.strip() for v in vals if v.strip()]
        if cleaned_vals:
            merged.setdefault(clean_dim, []).extend(cleaned_vals)
    return {k: tuple(dict.fromkeys(v)) for k, v in merged.items()}


async def _load_guardrail_context(
    services: ServicesDep,
    body: PlaygroundSqlRequest,
    *,
    restrict_to_datasource: str | None = None,
) -> tuple[GuardrailContext, list[str]]:
    snap = await services.asset_store.get_active_release(body.domain_code)
    if snap is None:
        raise NotFoundError(f"模块 '{body.domain_code}' 尚未发布生效版本")

    domain_datasources = sorted({tbl.datasource for tbl in snap.package.tables})
    if restrict_to_datasource is not None:
        ds_table_refs = frozenset(
            tbl.table_ref for tbl in snap.package.tables if tbl.datasource == restrict_to_datasource
        )
        scoped_allowed = (
            ds_table_refs.intersection(body.allowed_table_refs)
            if body.allowed_table_refs is not None
            else ds_table_refs
        )
        effective_allowed: frozenset[str] | None = scoped_allowed
        visible_refs: list[str] | None = sorted(scoped_allowed)
    else:
        effective_allowed = (
            frozenset(body.allowed_table_refs) if body.allowed_table_refs is not None else None
        )
        visible_refs = body.allowed_table_refs

    scope = AccessScope(
        allowed_table_refs=effective_allowed,
        can_view_masked=body.can_view_masked,
        can_view_confidential=body.can_view_confidential,
        rls_filters=_normalize_rls_filters(body.rls_filters),
        rls_bypass=body.rls_bypass,
    )
    table_refs = [tbl.table_ref for tbl in snap.package.tables]
    states = await services.warehouse_store.list_table_states(table_refs=table_refs)
    watermarks = {s.table_ref: s.watermark_date for s in states if s.watermark_date}
    drifts = await services.warehouse_store.list_drift_issues(
        domain_code=body.domain_code,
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
    ctx = GuardrailContext.from_release_package(
        snap.package,
        access_scope=scope,
        visible_table_refs=visible_refs,
        watermarks=watermarks,
        blocked_assets=blocked,
    )
    return ctx, domain_datasources


def _resolve_datasource_code(
    explicit_code: str | None,
    domain_datasources: list[str],
    domain_code: str,
) -> str:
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


@router.post("/retrieve")
async def playground_retrieve(
    body: PlaygroundRetrieveRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    scope = AccessScope(
        allowed_table_refs=(
            frozenset(body.allowed_table_refs) if body.allowed_table_refs is not None else None
        ),
        can_view_masked=body.can_view_masked,
        can_view_confidential=body.can_view_confidential,
    )
    result = await services.retriever.retrieve_context(
        body.query,
        domain_code=body.domain_code,
        access_scope=scope,
    )
    return ok(serialize_value(result))


@router.post("/expand-table")
async def playground_expand_table(
    body: PlaygroundExpandTableRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    scope = AccessScope(
        can_view_masked=body.can_view_masked,
        can_view_confidential=body.can_view_confidential,
    )
    result = await services.retriever.expand_table(
        body.domain_code,
        body.table_ref,
        access_scope=scope,
    )
    return ok(serialize_value(result))


@router.post("/join-paths")
async def playground_join_paths(
    body: PlaygroundJoinPathsRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    result = await services.retriever.find_join_paths(
        body.domain_code,
        body.from_table,
        body.to_table,
        max_hops=body.max_hops,
        max_paths=body.max_paths,
        offset=body.offset,
    )
    return ok(serialize_value(result))


@router.post("/check-sql")
async def playground_check_sql(
    body: PlaygroundSqlRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    ctx, domain_datasources = await _load_guardrail_context(services, body)
    dialect = body.dialect
    if dialect is None:
        if body.datasource_code or len(domain_datasources) == 1:
            ds_code = body.datasource_code or domain_datasources[0]
            ds = await services.warehouse_store.get_datasource(ds_code, include_disabled=True)
            dialect = ds.engine if ds is not None else "doris"
        else:
            dialect = "doris"

    decision = services.executor.guardrail.validate_and_rewrite(body.sql, ctx, dialect=dialect)
    return ok(
        {
            "dialect": dialect,
            "decision": serialize_value(decision),
        }
    )


@router.post("/run-sql")
async def playground_run_sql(
    body: PlaygroundSqlRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    snap = await services.asset_store.get_active_release(body.domain_code)
    if snap is None:
        raise NotFoundError(f"模块 '{body.domain_code}' 尚未发布生效版本")
    domain_datasources = sorted({tbl.datasource for tbl in snap.package.tables})
    ds_code = _resolve_datasource_code(body.datasource_code, domain_datasources, body.domain_code)
    ctx, _ = await _load_guardrail_context(services, body, restrict_to_datasource=ds_code)
    adapter, default_db = await services.warehouse_store.open_adapter(ds_code)
    result = await services.executor.execute(
        body.sql,
        ctx,
        adapter,
        max_rows=body.max_rows,
        database=default_db,
    )
    return ok(serialize_value(result))
