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
from datapilot.core.errors import FailClosedError, RecoverableToolError, RetryableTransientError
from datapilot.semantic.drafter import SemanticDrafter
from datapilot.semantic.models import (
    BusinessRule,
    CertifiedFewShot,
    SemanticBundle,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
    compute_schema_fingerprint,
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


class DraftPreviewTableItem(BaseModel):
    """Candidate drafted table paired with schema-diff metadata against existing catalog."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table: TableCatalogEntry
    sync_state: Literal["new", "unchanged", "drifted"]
    existing_table_id: str | None = None
    existing_status: str | None = None
    added_columns: list[str] = Field(default_factory=list)
    removed_columns: list[str] = Field(default_factory=list)


class DraftPreviewResponse(BaseModel):
    """Read-only scan preview payload returned before any PostgreSQL write."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    datasource_id: str
    datasource_name: str
    dialect: str
    tables: list[DraftPreviewTableItem] = Field(default_factory=list)
    anchors: list[ValueAnchor] = Field(default_factory=list)
    sampling_circuit_opened: bool = False
    errors: list[str] = Field(default_factory=list)


class DraftCommitRequest(BaseModel):
    """Selective commit payload carrying admin-reviewed tables and value anchors."""

    model_config = ConfigDict(extra="forbid")

    tables: list[TableCatalogEntry] = Field(min_length=1)
    anchors: list[ValueAnchor] = Field(default_factory=list)
    target_status: Literal["draft", "certified"] = "draft"
    rebuild_embeddings: bool = False


class AffectedMetricNotice(BaseModel):
    """Certified metric automatically marked incompatible after a table schema drift commit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    display_name: str
    table_fqn: str


class DraftCommitResponse(BaseModel):
    """Commit outcome counts returned after persisting selected reviewed tables."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    datasource_id: str
    target_status: Literal["draft", "certified"]
    tables_committed: int
    columns_committed: int
    value_anchors_upserted: int
    drifted_tables: int
    affected_metrics: list[AffectedMetricNotice] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    embedding_result: dict[str, Any] | None = None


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


SemanticAssetKind = Literal["tables", "metrics", "terms", "rules", "fewshots", "value_anchors"]


class SemanticBatchDeleteRequest(BaseModel):
    """Batch delete request for semantic catalog assets."""

    model_config = ConfigDict(extra="forbid")

    asset_type: SemanticAssetKind
    ids: list[str] = Field(min_length=1, max_length=500)


class SemanticBatchDeleteResponse(BaseModel):
    """Batch delete outcome counts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_type: SemanticAssetKind
    deleted: int
    requested: int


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


async def _resolve_active_datasource(datasource_id: str, runtime: WorkbenchRuntime) -> Any:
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
    return rec


@router.post(
    "/datasources/{datasource_id}/draft-preview",
    response_model=DraftPreviewResponse,
    dependencies=[Depends(require_csrf)],
)
async def preview_datasource_draft(
    datasource_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    body: DraftDatasourceRequest | None = None,
) -> DraftPreviewResponse:
    """Scan a datasource read-only and return schema-diff candidates without writing to PG."""
    sem_store = _require_semantic_store(runtime)
    rec = await _resolve_active_datasource(datasource_id, runtime)
    assert runtime.cipher is not None
    adapter = build_adapter_for_record(rec, runtime.cipher)
    opts = body or DraftDatasourceRequest()
    drafter = SemanticDrafter(
        adapter,
        datasource_id=rec.id,
        dialect=rec.dialect,
        sample_limit=opts.sample_limit,
    )
    draft_result = await drafter.draft_tables(opts.table_names)
    existing_bundle = await sem_store.export_bundle(datasource_id=rec.id)
    existing_by_fqn = {tbl.table_fqn.strip().lower(): tbl for tbl in existing_bundle.tables}

    preview_items: list[DraftPreviewTableItem] = []
    for tbl in draft_result.tables:
        existing = existing_by_fqn.get(tbl.table_fqn.strip().lower())
        if existing is None:
            preview_items.append(DraftPreviewTableItem(table=tbl, sync_state="new"))
            continue
        new_fp = tbl.schema_fingerprint or compute_schema_fingerprint(
            [(c.column_name, c.data_type) for c in tbl.columns]
        )
        old_fp = existing.schema_fingerprint or compute_schema_fingerprint(
            [(c.column_name, c.data_type) for c in existing.columns]
        )
        old_cols = {c.column_name.strip().lower() for c in existing.columns}
        new_cols = {c.column_name.strip().lower() for c in tbl.columns}
        added = sorted(new_cols - old_cols)
        removed = sorted(old_cols - new_cols)
        if new_fp == old_fp and not added and not removed:
            sync_state: Literal["new", "unchanged", "drifted"] = "unchanged"
        else:
            sync_state = "drifted"
        preview_items.append(
            DraftPreviewTableItem(
                table=tbl.model_copy(
                    update={
                        "display_name": existing.display_name or tbl.display_name,
                        "description": existing.description or tbl.description,
                        "table_role": existing.table_role,
                    }
                ),
                sync_state=sync_state,
                existing_table_id=existing.id or None,
                existing_status=existing.status,
                added_columns=added,
                removed_columns=removed,
            )
        )

    order = {"new": 0, "drifted": 1, "unchanged": 2}
    preview_items.sort(key=lambda item: (order[item.sync_state], item.table.table_fqn))
    return DraftPreviewResponse(
        datasource_id=rec.id,
        datasource_name=rec.name,
        dialect=rec.dialect,
        tables=preview_items,
        anchors=list(draft_result.anchors),
        sampling_circuit_opened=draft_result.sampling_circuit_opened,
        errors=list(draft_result.errors),
    )


@router.post(
    "/datasources/{datasource_id}/draft-commit",
    response_model=DraftCommitResponse,
    dependencies=[Depends(require_csrf)],
)
async def commit_datasource_draft(
    datasource_id: str,
    body: DraftCommitRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> DraftCommitResponse:
    """Persist only the admin-selected, reviewed tables and matching value anchors."""
    sem_store = _require_semantic_store(runtime)
    rec = await _resolve_active_datasource(datasource_id, runtime)
    existing_bundle = await sem_store.export_bundle(datasource_id=rec.id)
    existing_by_fqn = {tbl.table_fqn.strip().lower(): tbl for tbl in existing_bundle.tables}

    normalized_tables: list[TableCatalogEntry] = []
    committed_fqns: set[str] = set()
    drifted_fqns: list[str] = []
    for tbl in body.tables:
        key = tbl.table_fqn.strip().lower()
        existing = existing_by_fqn.get(key)
        fp = compute_schema_fingerprint([(c.column_name, c.data_type) for c in tbl.columns])
        is_drifted = False
        if existing is not None:
            old_fp = existing.schema_fingerprint or compute_schema_fingerprint(
                [(c.column_name, c.data_type) for c in existing.columns]
            )
            old_cols = {c.column_name.strip().lower() for c in existing.columns}
            new_cols = {c.column_name.strip().lower() for c in tbl.columns}
            if (old_fp and fp and old_fp != fp) or old_cols != new_cols:
                is_drifted = True
                drifted_fqns.append(tbl.table_fqn)
        existing_col_map = (
            {c.column_name.strip().lower(): c for c in existing.columns}
            if existing is not None
            else {}
        )
        # Preserve already-certified column descriptions when admin left candidate blank.
        merged_cols = []
        for col in tbl.columns:
            prev_col = existing_col_map.get(col.column_name.strip().lower())
            desc = col.description
            if (
                prev_col is not None
                and prev_col.status == "certified"
                and not desc.strip()
                and prev_col.description
            ):
                desc = prev_col.description
            col_status = (
                "certified"
                if body.target_status == "certified"
                else (prev_col.status if prev_col is not None else "draft")
            )
            merged_cols.append(col.model_copy(update={"description": desc, "status": col_status}))

        if body.target_status == "certified":
            tbl_status = "certified"
        elif existing is not None and existing.status == "certified":
            tbl_status = "incompatible" if is_drifted else "certified"
        else:
            tbl_status = "draft"
        merged_tbl = tbl.model_copy(
            update={
                "id": (existing.id if existing is not None and existing.id else tbl.id),
                "datasource_id": rec.id,
                "dialect": rec.dialect,
                "schema_fingerprint": fp,
                "status": tbl_status,
                "columns": tuple(merged_cols),
            }
        )
        normalized_tables.append(merged_tbl)
        committed_fqns.add(key)

    filtered_anchors = tuple(
        anchor for anchor in body.anchors if anchor.table_fqn.strip().lower() in committed_fqns
    )
    bundle = SemanticBundle(tables=tuple(normalized_tables), value_anchors=filtered_anchors)
    counts, raw_affected = await sem_store.commit_draft_bundle(
        bundle, drifted_table_fqns=drifted_fqns
    )
    affected_metrics = [AffectedMetricNotice.model_validate(item) for item in raw_affected]

    warnings: list[str] = []
    if affected_metrics:
        names = "、".join(item.display_name or item.name for item in affected_metrics)
        warnings.append(
            f"检测到表结构漂移，已自动将 {len(affected_metrics)} 个依赖的已认证指标"
            f"标为不兼容（{names}），请核对公式后一键重新认证。"
        )
    emb_result: dict[str, Any] | None = None
    if body.rebuild_embeddings and runtime.llm_router is not None:
        if runtime.llm_router.is_embed_configured:
            embed_model = runtime.llm_router.settings.embed_model or ""
            try:
                emb_result = await sem_store.rebuild_embeddings(
                    runtime.llm_router, model_name=embed_model
                )
            except (RetryableTransientError, FailClosedError) as exc:
                warnings.append(
                    f"语义资产已成功导入，但向量索引重建失败：{exc.message}（可稍后点击「重建向量索引」重试）"
                )
        else:
            warnings.append("Embed 模型尚未启用，已跳过自动重建向量索引。")
    return DraftCommitResponse(
        datasource_id=rec.id,
        target_status=body.target_status,
        tables_committed=counts.get("tables", 0),
        columns_committed=counts.get("columns", 0),
        value_anchors_upserted=counts.get("value_anchors", 0),
        drifted_tables=len(drifted_fqns),
        affected_metrics=affected_metrics,
        warnings=warnings,
        embedding_result=emb_result,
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
    matched = await sem_store.get_table_by_fqn(body.datasource_id, body.table_fqn)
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
    matched = await sem_store.get_metric_by_name(body.name)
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
    matched = await sem_store.get_term_by_name(body.name)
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
    matched = await sem_store.get_rule_by_key(body.rule_key)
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
    matched = await sem_store.get_fewshot_by_key(body.question, body.dialect)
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
    matched = await sem_store.get_value_anchor_by_key(
        body.table_fqn, body.column_name, body.raw_value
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
            try:
                emb_result = await sem_store.rebuild_embeddings(
                    runtime.llm_router, model_name=embed_model
                )
            except (RetryableTransientError, FailClosedError) as exc:
                warnings.append(
                    f"语义资产已成功导入，但向量索引重建失败：{exc.message}（可稍后点击「重建向量索引」重试）"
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


@router.post(
    "/batch-delete",
    response_model=SemanticBatchDeleteResponse,
    dependencies=[Depends(require_csrf)],
)
async def batch_delete_semantic_assets(
    body: SemanticBatchDeleteRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> SemanticBatchDeleteResponse:
    """Batch-delete selected semantic catalog assets by type and ID list."""
    sem_store = _require_semantic_store(runtime)
    deleters = {
        "tables": sem_store.delete_table,
        "metrics": sem_store.delete_metric,
        "terms": sem_store.delete_term,
        "rules": sem_store.delete_rule,
        "fewshots": sem_store.delete_fewshot,
        "value_anchors": sem_store.delete_value_anchor,
    }
    delete_fn = deleters[body.asset_type]
    unique_ids = list(dict.fromkeys(i.strip() for i in body.ids if i.strip()))
    deleted = 0
    for asset_id in unique_ids:
        if await delete_fn(asset_id):
            deleted += 1
    return SemanticBatchDeleteResponse(
        asset_type=body.asset_type,
        deleted=deleted,
        requested=len(unique_ids),
    )


__all__ = [
    "DraftCommitRequest",
    "DraftCommitResponse",
    "DraftDatasourceRequest",
    "SemanticAssetKind",
    "SemanticBatchDeleteRequest",
    "SemanticBatchDeleteResponse",
    "DraftDatasourceResponse",
    "DraftPreviewResponse",
    "DraftPreviewTableItem",
    "RebuildEmbeddingsResponse",
    "SemanticImportRequest",
    "SemanticImportResponse",
    "router",
]
