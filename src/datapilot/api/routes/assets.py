"""Domain summaries, semantic asset CRUD, impact analysis, and live join probe routes."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from datapilot.api.deps import ActorDep, ServicesDep, require_admin_auth
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    AssetStatusChangeRequest,
    AssetUpsertRequest,
    JoinProbeRequest,
    serialize_stored_asset,
    serialize_value,
)
from datapilot.core.errors import NotFoundError
from datapilot.db.tables import (
    semantic_active_releases,
    semantic_assets,
    semantic_domain_releases,
    semantic_proposals,
)
from datapilot.semantic.assets import AssetType, DomainAsset, compute_asset_key, ensure_asset_code
from datapilot.semantic.release import parse_release_package

router = APIRouter(
    prefix="/api/v1/semantic",
    tags=["assets"],
    dependencies=[Depends(require_admin_auth)],
)


@router.get("/domains")
async def list_domain_summaries(
    services: ServicesDep,
    include_disabled: bool = True,
) -> ApiResponse[list[dict[str, Any]]]:
    """Return domain cards enriched with active version, asset counts, drift & proposal counts."""
    domains = await services.asset_store.list_assets(
        AssetType.DOMAIN,
        include_disabled=include_disabled,
    )

    async with services.engine.connect() as conn:
        active_rel_rows = (
            await conn.execute(
                select(
                    semantic_active_releases.c.domain_code,
                    semantic_active_releases.c.release_id,
                    semantic_domain_releases.c.version,
                    semantic_domain_releases.c.published_at,
                    semantic_domain_releases.c.published_by,
                    semantic_domain_releases.c.package,
                ).join(
                    semantic_domain_releases,
                    semantic_active_releases.c.release_id == semantic_domain_releases.c.id,
                )
            )
        ).mappings()
        active_release_by_domain = {str(r["domain_code"]): dict(r) for r in active_rel_rows}

        active_asset_rows = (
            await conn.execute(
                select(
                    semantic_assets.c.asset_type,
                    semantic_assets.c.domain_code,
                    semantic_assets.c.table_ref,
                    semantic_assets.c.content,
                ).where(semantic_assets.c.status == "active")
            )
        ).mappings()
        counts_by_domain: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        table_children_by_ref: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        joins_active: list[dict[str, Any]] = []
        for row in active_asset_rows:
            a_type = str(row["asset_type"])
            if a_type in {"metric", "rule", "verified_query"} and row["domain_code"]:
                counts_by_domain[str(row["domain_code"])][a_type] += 1
            elif a_type in {"column", "value_anchor"} and row["table_ref"]:
                table_children_by_ref[str(row["table_ref"])][a_type] += 1
            elif a_type == "join" and isinstance(row["content"], dict):
                joins_active.append(row["content"])

        prop_rows = (
            await conn.execute(
                select(semantic_proposals.c.domain_code).where(
                    semantic_proposals.c.status == "pending"
                )
            )
        ).mappings()
        pending_props_by_domain: dict[str, int] = defaultdict(int)
        for row in prop_rows:
            if row["domain_code"]:
                pending_props_by_domain[str(row["domain_code"])] += 1

    # Batch-fetch open drift issues once to avoid N+1 DB queries across domains.
    all_open_drifts = await services.warehouse_store.list_drift_issues(include_resolved=False)
    domain_drift_counts: dict[str, int] = defaultdict(int)
    global_open_drifts: list[tuple[str, str]] = []
    for drift in all_open_drifts:
        if drift.domain_code is not None:
            domain_drift_counts[drift.domain_code] += 1
        else:
            global_open_drifts.append((drift.asset_type.value, drift.asset_key))

    summaries: list[dict[str, Any]] = []
    for stored in domains:
        if not isinstance(stored.asset, DomainAsset):
            continue
        dom = stored.asset
        bound_set = set(dom.table_refs)
        col_count = sum(table_children_by_ref[ref]["column"] for ref in bound_set)
        va_count = sum(table_children_by_ref[ref]["value_anchor"] for ref in bound_set)
        join_count = sum(
            1
            for j in joins_active
            if (j.get("scope") is None or j.get("scope") == dom.code)
            and j.get("left_table_ref") in bound_set
            and j.get("right_table_ref") in bound_set
        )
        rel_info = active_release_by_domain.get(dom.code)
        open_drift = domain_drift_counts[dom.code]
        if rel_info and global_open_drifts:
            pkg = parse_release_package(rel_info["package"])
            global_pairs: set[tuple[str, str]] = {
                (AssetType.TABLE.value, tbl.table_ref) for tbl in pkg.tables
            }
            for join in pkg.joins:
                if join.scope is None:
                    global_pairs.add((AssetType.JOIN.value, compute_asset_key(join)))
            for anchor in pkg.value_anchors:
                global_pairs.add((AssetType.VALUE_ANCHOR.value, compute_asset_key(anchor)))
            open_drift += sum(1 for pair in global_open_drifts if pair in global_pairs)
        summaries.append(
            {
                "code": dom.code,
                "name": dom.name,
                "description": dom.description,
                "synonyms": list(dom.synonyms),
                "table_refs": list(dom.table_refs),
                "status": stored.status,
                "updated_by": stored.updated_by,
                "updated_at": stored.updated_at.isoformat(),
                "active_version": int(rel_info["version"]) if rel_info else None,
                "active_release_id": int(rel_info["release_id"]) if rel_info else None,
                "published_at": (
                    rel_info["published_at"].isoformat()
                    if rel_info and rel_info["published_at"]
                    else None
                ),
                "published_by": rel_info["published_by"] if rel_info else None,
                "asset_counts": {
                    "table": len(dom.table_refs),
                    "column": col_count,
                    "value_anchor": va_count,
                    "join": join_count,
                    "metric": counts_by_domain[dom.code]["metric"],
                    "rule": counts_by_domain[dom.code]["rule"],
                    "verified_query": counts_by_domain[dom.code]["verified_query"],
                },
                "open_drift_count": open_drift,
                "pending_proposal_count": pending_props_by_domain[dom.code],
            }
        )
    return ok(summaries)


@router.get("/assets")
async def list_assets(
    services: ServicesDep,
    asset_type: AssetType | None = None,
    domain_code: str | None = None,
    table_ref: str | None = None,
    include_disabled: bool = True,
) -> ApiResponse[list[dict[str, Any]]]:
    types_to_query = [asset_type] if asset_type is not None else list(AssetType)
    results: list[dict[str, Any]] = []
    for a_type in types_to_query:
        items = await services.asset_store.list_assets(
            a_type,
            domain_code=domain_code,
            table_ref=table_ref,
            include_disabled=include_disabled,
        )
        results.extend(serialize_stored_asset(item) for item in items)
    return ok(results)


@router.get("/assets/detail")
async def get_asset_detail(
    asset_type: AssetType,
    asset_key: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    item = await services.asset_store.get_asset(asset_type, asset_key)
    if item is None:
        raise NotFoundError(f"语义资产不存在: {asset_type.value}|{asset_key}")
    return ok(serialize_stored_asset(item))


@router.post("/assets")
async def upsert_asset(
    body: AssetUpsertRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    prepared = ensure_asset_code(body.asset_type, body.payload)
    stored = await services.asset_store.upsert_asset(body.asset_type, prepared, actor=actor)
    return ok(serialize_stored_asset(stored))


@router.post("/assets/disable")
async def disable_asset(
    body: AssetStatusChangeRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    stored = await services.asset_store.disable_asset(
        body.asset_type,
        body.asset_key,
        actor=actor,
    )
    return ok(serialize_stored_asset(stored))


@router.post("/assets/enable")
async def enable_asset(
    body: AssetStatusChangeRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    stored = await services.asset_store.enable_asset(
        body.asset_type,
        body.asset_key,
        actor=actor,
    )
    return ok(serialize_stored_asset(stored))


@router.get("/impact")
async def analyze_impact(
    asset_type: AssetType,
    asset_key: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    report = await services.asset_store.analyze_impact(asset_type, asset_key)
    return ok(serialize_value(report))


@router.post("/joins/probe")
async def probe_join(
    body: JoinProbeRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    result = await services.warehouse_store.probe_join(body.join_key)
    return ok(serialize_value(result))
