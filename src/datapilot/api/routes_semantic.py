"""Super-admin semantic catalog governance, automated drafting, YAML import/export, and indexing."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_admin_user,
    require_csrf,
)
from datapilot.api.runtime_reload import build_adapter_for_record
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.semantic.drafter import SemanticDrafter
from datapilot.semantic.models import (
    BusinessRule,
    CertifiedFewShot,
    SemanticBundle,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)
from datapilot.semantic.store import SemanticStore, parse_semantic_bundle_payload

router = APIRouter(
    prefix="/api/v1/admin/semantic",
    tags=["admin-semantic"],
    dependencies=[Depends(require_admin_user)],
)


class DraftDatasourceRequest(BaseModel):
    """Optional parameters when running one-click SemanticDrafter on a datasource."""

    model_config = ConfigDict(extra="forbid")

    table_names: list[str] | None = None
    sample_limit: int = Field(default=1_000, ge=10, le=10_000)


class DraftDatasourceResponse(BaseModel):
    """Summary returned after automated SemanticDrafter scan and upsert."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    datasource_id: str
    tables_drafted: int
    columns_drafted: int
    value_anchors_upserted: int
    drifted_tables: int
    errors: list[str] = Field(default_factory=list)


class SemanticImportRequest(BaseModel):
    """YAML or JSON SemanticBundle import payload supporting dry-run preview."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1)
    dry_run: bool = False
    rebuild_embeddings: bool = False


class SemanticImportResponse(BaseModel):
    """Preview or committed counts returned from semantic bundle import."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dry_run: bool
    counts: dict[str, int]
    warnings: list[str] = Field(default_factory=list)
    embedding_result: dict[str, Any] | None = None


class RebuildEmbeddingsResponse(BaseModel):
    """Batch embedding rebuild statistics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_name: str
    dimensions: int
    indexed: int
    skipped: int
    total: int


def _require_semantic_store(runtime: WorkbenchRuntime) -> SemanticStore:
    if not isinstance(runtime.semantic_store, SemanticStore):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "SEMANTIC_STORE_UNAVAILABLE", "message": "语义资产存储未初始化。"},
        )
    return runtime.semantic_store


async def _build_datasource_lookup(runtime: WorkbenchRuntime) -> dict[str, tuple[str, str]]:
    if runtime.datasource_repo is None:
        return {}
    records = await runtime.datasource_repo.list_all(active_only=False)
    lookup: dict[str, tuple[str, str]] = {}
    for rec in records:
        pair = (rec.id, rec.dialect)
        lookup[rec.id] = pair
        lookup[rec.name] = pair
        lookup[rec.name.lower()] = pair
    return lookup


@router.post(
    "/datasources/{datasource_id}/draft",
    response_model=DraftDatasourceResponse,
    dependencies=[Depends(require_csrf)],
)
async def draft_datasource_schema(
    datasource_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    body: DraftDatasourceRequest | None = None,
) -> DraftDatasourceResponse:
    """Run SemanticDrafter against a live Doris/MySQL datasource and persist draft metadata."""
    sem_store = _require_semantic_store(runtime)
    if runtime.datasource_repo is None or runtime.cipher is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SECRET_KEY_NOT_CONFIGURED",
                "message": "数据源加密模块未配置，无法连接数仓扫描。",
            },
        )
    rec = await runtime.datasource_repo.get_by_id(datasource_id)
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "DATASOURCE_NOT_FOUND",
                "message": f"数据源 '{datasource_id}' 不存在。",
            },
        )
    adapter = build_adapter_for_record(rec, runtime.cipher)
    opts = body or DraftDatasourceRequest()
    drafter = SemanticDrafter(
        adapter,
        datasource_id=rec.id,
        dialect=rec.dialect,
        sample_limit=opts.sample_limit,
    )
    draft_result = await drafter.draft_tables(opts.table_names)
    counts = await sem_store.upsert_draft_result(draft_result)
    return DraftDatasourceResponse(
        datasource_id=rec.id,
        tables_drafted=counts.get("tables_upserted", 0),
        columns_drafted=counts.get("columns_upserted", 0),
        value_anchors_upserted=counts.get("anchors_upserted", 0),
        drifted_tables=counts.get("drifted_tables", 0),
        errors=list(draft_result.errors),
    )


@router.get("/catalog", response_model=SemanticBundle)
async def get_semantic_catalog(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    datasource_id: str | None = Query(default=None),
    domain: str | None = Query(default=None),
) -> SemanticBundle:
    """Return full structured semantic assets (tables, columns, metrics, terms, rules, shots)."""
    sem_store = _require_semantic_store(runtime)
    return await sem_store.export_bundle(datasource_id=datasource_id, domain=domain)


@router.get("/tables", response_model=list[TableCatalogEntry])
async def list_semantic_tables(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    datasource_id: str | None = Query(default=None),
    domain: str | None = Query(default=None),
) -> list[TableCatalogEntry]:
    """List semantic tables with full column definitions."""
    sem_store = _require_semantic_store(runtime)
    bundle = await sem_store.export_bundle(datasource_id=datasource_id, domain=domain)
    return list(bundle.tables)


@router.get("/tables/{table_id}", response_model=TableCatalogEntry)
async def get_semantic_table(
    table_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> TableCatalogEntry:
    """Fetch a single semantic table with all of its columns."""
    sem_store = _require_semantic_store(runtime)
    found = await sem_store.get_table(table_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    return found


@router.post(
    "/tables",
    response_model=TableCatalogEntry,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_semantic_table(
    body: TableCatalogEntry,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> TableCatalogEntry:
    """Create or update a semantic table and its columns."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(tables=(body,)))
    bundle = await sem_store.export_bundle(datasource_id=body.datasource_id)
    matched = next((t for t in bundle.tables if t.table_fqn == body.table_fqn), None)
    return matched or body


@router.put(
    "/tables/{table_id}",
    response_model=TableCatalogEntry,
    dependencies=[Depends(require_csrf)],
)
async def update_semantic_table(
    table_id: str,
    body: TableCatalogEntry,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> TableCatalogEntry:
    """Update a semantic table and its column metadata by ID."""
    sem_store = _require_semantic_store(runtime)
    existing = await sem_store.get_table(table_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    updated_entry = body.model_copy(update={"id": table_id})
    refreshed = await sem_store.update_table_by_id(table_id, updated_entry)
    if refreshed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    return refreshed


@router.post(
    "/tables/{table_id}/certify",
    response_model=TableCatalogEntry,
    dependencies=[Depends(require_csrf)],
)
async def certify_semantic_table(
    table_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> TableCatalogEntry:
    """Promote a semantic table and its draft columns to certified status."""
    sem_store = _require_semantic_store(runtime)
    ok = await sem_store.certify_table(table_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    refreshed = await sem_store.get_table(table_id)
    if refreshed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    return refreshed


@router.delete(
    "/tables/{table_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_semantic_table(
    table_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a semantic table and its cascading columns and value anchors."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_table(table_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TABLE_NOT_FOUND", "message": f"表 '{table_id}' 不存在。"},
        )
    return {"status": "ok"}


@router.get("/metrics", response_model=list[SemanticMetric])
async def list_semantic_metrics(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    domain: str | None = Query(default=None),
) -> list[SemanticMetric]:
    """List governed business metrics."""
    sem_store = _require_semantic_store(runtime)
    return list((await sem_store.export_bundle(domain=domain)).metrics)


@router.post(
    "/metrics",
    response_model=SemanticMetric,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_semantic_metric(
    body: SemanticMetric,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> SemanticMetric:
    """Create or update a governed business metric (including multi-table routes[])."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(metrics=(body,)))
    matched = next(
        (m for m in (await sem_store.export_bundle()).metrics if m.name == body.name), None
    )
    return matched or body


@router.post(
    "/metrics/{metric_name}/certify",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def certify_semantic_metric(
    metric_name: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Promote a business metric to certified status."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.certify_metric(metric_name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "SEMANTIC_METRIC_NOT_FOUND",
                "message": f"指标 '{metric_name}' 不存在。",
            },
        )
    return {"status": "ok"}


@router.delete(
    "/metrics/{metric_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_semantic_metric(
    metric_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a semantic metric by ID."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_metric(metric_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_METRIC_NOT_FOUND", "message": f"指标 '{metric_id}' 不存在。"},
        )
    return {"status": "ok"}


@router.get("/terms", response_model=list[SemanticTerm])
async def list_semantic_terms(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    domain: str | None = Query(default=None),
) -> list[SemanticTerm]:
    """List business glossary terms."""
    sem_store = _require_semantic_store(runtime)
    return list((await sem_store.export_bundle(domain=domain)).terms)


@router.post(
    "/terms",
    response_model=SemanticTerm,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_semantic_term(
    body: SemanticTerm,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> SemanticTerm:
    """Create or update a business glossary term."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(terms=(body,)))
    matched = next(
        (t for t in (await sem_store.export_bundle()).terms if t.name == body.name), None
    )
    return matched or body


@router.delete(
    "/terms/{term_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_semantic_term(
    term_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a business glossary term by ID."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_term(term_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_TERM_NOT_FOUND", "message": f"术语 '{term_id}' 不存在。"},
        )
    return {"status": "ok"}


@router.get("/rules", response_model=list[BusinessRule])
async def list_semantic_rules(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[BusinessRule]:
    """List declarative business rules and caveats."""
    sem_store = _require_semantic_store(runtime)
    return list((await sem_store.export_bundle()).rules)


@router.post(
    "/rules",
    response_model=BusinessRule,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_semantic_rule(
    body: BusinessRule,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> BusinessRule:
    """Create or update a declarative business rule."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(rules=(body,)))
    matched = next(
        (r for r in (await sem_store.export_bundle()).rules if r.rule_key == body.rule_key), None
    )
    return matched or body


@router.delete(
    "/rules/{rule_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_semantic_rule(
    rule_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a declarative business rule by ID."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_rule(rule_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SEMANTIC_RULE_NOT_FOUND", "message": f"规则 '{rule_id}' 不存在。"},
        )
    return {"status": "ok"}


@router.get("/fewshots", response_model=list[CertifiedFewShot])
async def list_semantic_fewshots(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> list[CertifiedFewShot]:
    """List certified SQL few-shot exemplars."""
    sem_store = _require_semantic_store(runtime)
    return list((await sem_store.export_bundle()).fewshots)


@router.post(
    "/fewshots",
    response_model=CertifiedFewShot,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_semantic_fewshot(
    body: CertifiedFewShot,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> CertifiedFewShot:
    """Create or update a certified question-to-SQL exemplar."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(fewshots=(body,)))
    matched = next(
        (
            s
            for s in (await sem_store.export_bundle()).fewshots
            if s.question == body.question and s.dialect == body.dialect
        ),
        None,
    )
    return matched or body


@router.delete(
    "/fewshots/{fewshot_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_semantic_fewshot(
    fewshot_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a certified few-shot exemplar by ID."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_fewshot(fewshot_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "SEMANTIC_FEWSHOT_NOT_FOUND",
                "message": f"样例 '{fewshot_id}' 不存在。",
            },
        )
    return {"status": "ok"}


@router.get("/value-anchors", response_model=list[ValueAnchor])
async def list_value_anchors(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    datasource_id: str | None = Query(default=None),
) -> list[ValueAnchor]:
    """List high-frequency literal value anchors."""
    sem_store = _require_semantic_store(runtime)
    return list((await sem_store.export_bundle(datasource_id=datasource_id)).value_anchors)


@router.post(
    "/value-anchors",
    response_model=ValueAnchor,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def upsert_value_anchor(
    body: ValueAnchor,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ValueAnchor:
    """Create or update a value anchor alias mapping."""
    sem_store = _require_semantic_store(runtime)
    await sem_store.import_bundle(SemanticBundle(value_anchors=(body,)))
    matched = next(
        (
            a
            for a in (await sem_store.export_bundle()).value_anchors
            if a.table_fqn == body.table_fqn
            and a.column_name == body.column_name
            and a.raw_value == body.raw_value
        ),
        None,
    )
    return matched or body


@router.delete(
    "/value-anchors/{anchor_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_value_anchor(
    anchor_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete a value anchor by ID."""
    sem_store = _require_semantic_store(runtime)
    if not await sem_store.delete_value_anchor(anchor_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "VALUE_ANCHOR_NOT_FOUND", "message": f"值锚点 '{anchor_id}' 不存在。"},
        )
    return {"status": "ok"}


@router.post(
    "/import",
    response_model=SemanticImportResponse,
    dependencies=[Depends(require_csrf)],
)
async def import_semantic_bundle(
    body: SemanticImportRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> SemanticImportResponse:
    """Validate (dry_run) or idempotently import a YAML/JSON SemanticBundle into PostgreSQL."""
    sem_store = _require_semantic_store(runtime)
    ds_lookup = await _build_datasource_lookup(runtime)
    try:
        bundle, warnings = parse_semantic_bundle_payload(
            body.content,
            datasource_lookup=ds_lookup if ds_lookup else None,
        )
    except RecoverableToolError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "message": exc.message},
        ) from None

    preview_counts = {
        "tables": len(bundle.tables),
        "columns": sum(len(t.columns) for t in bundle.tables),
        "terms": len(bundle.terms),
        "metrics": len(bundle.metrics),
        "rules": len(bundle.rules),
        "events": len(bundle.events),
        "value_anchors": len(bundle.value_anchors),
        "fewshots": len(bundle.fewshots),
    }
    if body.dry_run:
        return SemanticImportResponse(dry_run=True, counts=preview_counts, warnings=warnings)

    counts = await sem_store.import_bundle(bundle)
    emb_result: dict[str, Any] | None = None
    if body.rebuild_embeddings and runtime.llm_router is not None:
        if runtime.llm_router.is_embed_configured:
            embed_model = runtime.llm_router.settings.embed_model or ""
            emb_result = await sem_store.rebuild_embeddings(
                runtime.llm_router, model_name=embed_model
            )
        else:
            warnings.append("Embed 模型尚未启用，已跳过自动重建向量索引。")
    return SemanticImportResponse(
        dry_run=False,
        counts=counts,
        warnings=warnings,
        embedding_result=emb_result,
    )


@router.get("/export")
async def export_semantic_bundle(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    datasource_id: str | None = Query(default=None),
    domain: str | None = Query(default=None),
    export_format: Annotated[Literal["yaml", "json"], Query(alias="format")] = "yaml",
) -> Response:
    """Export current semantic catalog assets as portable YAML or JSON."""
    sem_store = _require_semantic_store(runtime)
    if export_format == "json":
        bundle = await sem_store.export_bundle(datasource_id=datasource_id, domain=domain)
        return Response(
            content=bundle.model_dump_json(indent=2),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="datapilot_semantic_bundle.json"'
            },
        )
    yaml_text = await sem_store.export_yaml(datasource_id=datasource_id, domain=domain)
    return Response(
        content=yaml_text,
        media_type="application/x-yaml; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="datapilot_semantic_bundle.yaml"'},
    )


@router.post(
    "/embeddings/rebuild",
    response_model=RebuildEmbeddingsResponse,
    dependencies=[Depends(require_csrf)],
)
async def rebuild_semantic_embeddings(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> RebuildEmbeddingsResponse:
    """Batch-index active semantic assets via the configured Embed model."""
    sem_store = _require_semantic_store(runtime)
    if runtime.llm_router is None or not runtime.llm_router.is_embed_configured:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "EMBED_NOT_CONFIGURED",
                "message": "Embedding 模型未启用，请先在「模型配置」中配置并开启 Embed 模型。",
            },
        )
    model_name = runtime.llm_router.settings.embed_model or ""
    try:
        res = await sem_store.rebuild_embeddings(runtime.llm_router, model_name=model_name)
    except FailClosedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": exc.message},
        ) from None
    return RebuildEmbeddingsResponse(**res)


__all__ = [
    "DraftDatasourceRequest",
    "DraftDatasourceResponse",
    "RebuildEmbeddingsResponse",
    "SemanticImportRequest",
    "SemanticImportResponse",
    "router",
]
