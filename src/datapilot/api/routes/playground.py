"""Retrieval and guarded SQL execution playground routes (strictly SafeQueryExecutor)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from datapilot.api.deps import ServicesDep, require_admin_auth, resolve_domain_datasource_code
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    PlaygroundExpandTableRequest,
    PlaygroundJoinPathsRequest,
    PlaygroundRetrieveRequest,
    PlaygroundSqlRequest,
    serialize_value,
)
from datapilot.core.errors import NotFoundError
from datapilot.data.executor import load_release_guardrail_context
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.semantic.retriever import AccessScope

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
    ctx, _ = await load_release_guardrail_context(
        services.asset_store,
        services.warehouse_store,
        body.domain_code,
        access_scope=scope,
        visible_table_refs=visible_refs,
    )
    return ctx, domain_datasources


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
    ds_code = resolve_domain_datasource_code(
        body.datasource_code, domain_datasources, body.domain_code
    )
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
