"""Lint, smoke preview, release publish/rollback, YAML I/O, and embedding sync routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from datapilot.api.deps import (
    ActorDep,
    OptionalActorHeader,
    ServicesDep,
    require_actor,
    require_admin_auth,
)
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    EmbeddingSyncRequest,
    RollbackRequest,
    YamlImportRequest,
    serialize_value,
)
from datapilot.core.errors import ConfigurationError, NotFoundError
from datapilot.semantic.assets import AssetType, DomainAsset
from datapilot.semantic.yaml_io import parse_yaml_assets

router = APIRouter(
    prefix="/api/v1/semantic",
    tags=["releases"],
    dependencies=[Depends(require_admin_auth)],
)


@router.get("/domains/{domain_code}/lint")
async def lint_domain(
    domain_code: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    report = await services.asset_store.lint_domain(domain_code)
    return ok(
        {
            "domain_code": report.domain_code,
            "ok": report.ok,
            "has_errors": report.has_errors,
            "error_count": len(report.errors),
            "warning_count": len(report.warnings),
            "issues": [serialize_value(item) for item in report.issues],
        }
    )


@router.post("/domains/{domain_code}/smoke-preview")
async def smoke_preview_domain(
    domain_code: str,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    report = await services.warehouse_store.smoke_preview_domain(domain_code)
    return ok(serialize_value(report))


@router.post("/domains/{domain_code}/publish")
async def publish_domain(
    domain_code: str,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    snapshot = await services.asset_store.publish(domain_code, actor=actor)
    return ok(serialize_value(snapshot))


@router.post("/domains/{domain_code}/rollback")
async def rollback_domain(
    domain_code: str,
    body: RollbackRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    snapshot = await services.asset_store.rollback(domain_code, body.version, actor=actor)
    return ok(serialize_value(snapshot))


@router.get("/domains/{domain_code}/releases")
async def list_domain_releases(
    domain_code: str,
    services: ServicesDep,
) -> ApiResponse[list[dict[str, Any]]]:
    summaries = await services.asset_store.list_releases(domain_code)
    return ok([serialize_value(item) for item in summaries])


@router.get("/domains/{domain_code}/releases/{version}")
async def get_domain_release(
    domain_code: str,
    version: int,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    snapshot = await services.asset_store.get_release(domain_code, version)
    if snapshot is None:
        raise NotFoundError(f"模块 '{domain_code}' 的发布版本 v{version} 不存在")
    return ok(serialize_value(snapshot))


@router.get("/domains/{domain_code}/yaml/export")
async def export_domain_yaml(
    domain_code: str,
    services: ServicesDep,
    include_disabled: bool = False,
) -> ApiResponse[dict[str, Any]]:
    yaml_text = await services.asset_store.export_domain_yaml(
        domain_code,
        include_disabled=include_disabled,
    )
    return ok(
        {
            "domain_code": domain_code,
            "include_disabled": include_disabled,
            "yaml_text": yaml_text,
        }
    )


@router.post("/yaml/import")
async def import_yaml(
    body: YamlImportRequest,
    services: ServicesDep,
    x_actor: OptionalActorHeader = None,
) -> ApiResponse[dict[str, Any]]:
    actor = None if body.preview else await require_actor(x_actor)
    items = parse_yaml_assets(body.yaml_text)
    plan = await services.asset_store.import_yaml(
        items,
        actor=actor,
        dry_run=body.preview,
    )
    return ok(
        {
            "preview": body.preview,
            "created_count": len(plan.created),
            "updated_count": len(plan.updated),
            "status_change_count": len(plan.status_changes),
            "unchanged_count": len(plan.unchanged),
            "disabled_warning_count": len(plan.disabled_warnings),
            "created": [
                {"asset_type": i.asset_type.value, "asset_key": i.asset_key, "source": i.source}
                for i in plan.created
            ],
            "updated": [
                {
                    "asset_type": d.item.asset_type.value,
                    "asset_key": d.item.asset_key,
                    "changed_fields": list(d.changed_fields),
                }
                for d in plan.updated
            ],
            "status_changes": [
                {
                    "asset_type": s.item.asset_type.value,
                    "asset_key": s.item.asset_key,
                    "old_status": s.old_status,
                    "new_status": s.new_status,
                }
                for s in plan.status_changes
            ],
            "disabled_warnings": [
                {"asset_type": i.asset_type.value, "asset_key": i.asset_key}
                for i in plan.disabled_warnings
            ],
        }
    )


@router.post("/embeddings/sync")
async def sync_embeddings(
    body: EmbeddingSyncRequest,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    if services.embedder is None:
        raise ConfigurationError(
            "未配置向量模型（DATAPILOT_EMBED_BASE_URL / DATAPILOT_EMBED_API_KEY / "
            "DATAPILOT_EMBED_MODEL），无法执行向量同步"
        )
    if body.force:
        results, stale_deleted = await services.asset_store.rebuild_embeddings(
            domain_code=body.domain_code,
            embedder=services.embedder,
        )
        return ok(
            {
                "results": [serialize_value(item) for item in results],
                "stale_deleted": stale_deleted,
            }
        )
    if body.domain_code is not None:
        result = await services.asset_store.sync_embeddings(
            body.domain_code,
            embedder=services.embedder,
        )
        return ok({"results": [serialize_value(result)], "stale_deleted": 0})

    domains = await services.asset_store.list_assets(AssetType.DOMAIN, include_disabled=False)
    synced: list[dict[str, Any]] = []
    for dom in domains:
        if not isinstance(dom.asset, DomainAsset):
            continue
        if await services.asset_store.get_active_release(dom.asset.code) is None:
            continue
        res = await services.asset_store.sync_embeddings(
            dom.asset.code,
            embedder=services.embedder,
        )
        synced.append(serialize_value(res))
    return ok({"results": synced, "stale_deleted": 0})
