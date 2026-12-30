"""Async PostgreSQL storage for semantic assets, releases, and active pointers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import psycopg
from sqlalchemy import (
    ColumnClause,
    ColumnElement,
    RowMapping,
    Select,
    TextClause,
    and_,
    func,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.errors import ConfigurationError, NotFoundError
from datapilot.data.adapters.base import PhysicalColumnInfo
from datapilot.db.tables import (
    semantic_active_releases,
    semantic_assets,
    semantic_domain_releases,
    semantic_drift_issues,
    warehouse_table_states,
)
from datapilot.llm.embedding import EmbeddingClient, EmbeddingError
from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    DomainAsset,
    SemanticAsset,
    compute_asset_key,
    extract_scope_columns,
    validate_asset,
)
from datapilot.semantic.embeddings import (
    EmbeddingSyncResult,
    rebuild_all_embeddings,
    sync_domain_embeddings,
)
from datapilot.semantic.errors import PublishError, YamlImportError
from datapilot.semantic.impact import ImpactReport, analyze_impact_records
from datapilot.semantic.linter import LintReport, lint_domain_records
from datapilot.semantic.probes import (
    DriftedAssetImpact,
    DriftKind,
    DriftStatus,
    PhysicalColumnDrift,
    asset_definition_changed,
    detect_missing_release_columns,
    find_drifted_release_assets,
)
from datapilot.semantic.release import (
    AssetRecord,
    ReleasePackage,
    build_release_package,
    parse_release_package,
)
from datapilot.semantic.yaml_io import (
    ImportPlan,
    YamlAssetItem,
    dump_domain_yaml,
    load_yaml_assets,
    plan_yaml_import,
)

__all__ = [
    "EmbeddingSyncResult",
    "ImpactReport",
    "ImportPlan",
    "LintReport",
    "NotFoundError",
    "PublishError",
    "ReleaseSnapshot",
    "ReleaseSummary",
    "SemanticAssetStore",
    "StoredAsset",
    "StoredDriftIssue",
    "YamlImportError",
]


@dataclass(frozen=True, slots=True)
class StoredAsset:
    """Persisted edit-area semantic asset row with audit metadata."""

    id: int
    asset_type: AssetType
    asset_key: str
    domain_code: str | None
    table_ref: str | None
    asset: SemanticAsset
    status: AssetStatus
    updated_by: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ReleaseSnapshot:
    """Immutable published module snapshot with metadata envelope."""

    release_id: int
    domain_code: str
    version: int
    published_by: str
    published_at: datetime
    package: ReleasePackage
    embedding_sync: EmbeddingSyncResult | None = None


@dataclass(frozen=True, slots=True)
class ReleaseSummary:
    """Release history entry without the snapshot package body."""

    release_id: int
    domain_code: str
    version: int
    published_by: str
    published_at: datetime
    is_active: bool


@dataclass(frozen=True, slots=True)
class StoredDriftIssue:
    """Persisted column-level schema drift record in semantic_drift_issues."""

    id: int
    domain_code: str | None
    asset_type: AssetType
    asset_key: str
    table_ref: str
    column_name: str | None
    drift_kind: DriftKind
    status: DriftStatus
    detail: str
    detected_at: datetime
    resolved_at: datetime | None


_JOIN_TYPE_PREDICATE = text("asset_type = 'join'")
_JOIN_LEFT_EXPR: ColumnClause[str] = literal_column("(content ->> 'left_table_ref')")
_JOIN_RIGHT_EXPR: ColumnClause[str] = literal_column("(content ->> 'right_table_ref')")


def _require_actor(actor: str) -> str:
    cleaned = actor.strip()
    if not cleaned:
        raise ValueError("actor must not be empty or whitespace")
    return cleaned


def _row_to_stored_asset(row: RowMapping) -> StoredAsset:
    asset_type = AssetType(row["asset_type"])
    asset = validate_asset(asset_type, row["content"], ignore_extra=False)
    raw_status = row["status"]
    if raw_status not in ("active", "disabled"):
        raise ValueError(f"invalid semantic_assets.status: {raw_status!r}")
    status: AssetStatus = raw_status
    return StoredAsset(
        id=int(row["id"]),
        asset_type=asset_type,
        asset_key=str(row["asset_key"]),
        domain_code=row["domain_code"],
        table_ref=row["table_ref"],
        asset=asset,
        status=status,
        updated_by=str(row["updated_by"]),
        updated_at=row["updated_at"],
    )


def _row_to_release_snapshot(row: RowMapping) -> ReleaseSnapshot:
    return ReleaseSnapshot(
        release_id=int(row["id"]),
        domain_code=str(row["domain_code"]),
        version=int(row["version"]),
        published_by=str(row["published_by"]),
        published_at=row["published_at"],
        package=parse_release_package(row["package"]),
    )


def _is_concurrent_publish_conflict(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    return isinstance(orig, (psycopg.errors.UniqueViolation, psycopg.errors.SerializationFailure))


def _row_to_drift_issue(row: RowMapping) -> StoredDriftIssue:
    raw_kind = row["drift_kind"]
    if raw_kind not in ("table_missing", "column_dropped", "column_type_changed"):
        raise ValueError(f"invalid semantic_drift_issues.drift_kind: {raw_kind!r}")
    raw_status = row["status"]
    if raw_status not in ("incompatible", "resolved"):
        raise ValueError(f"invalid semantic_drift_issues.status: {raw_status!r}")
    return StoredDriftIssue(
        id=int(row["id"]),
        domain_code=row["domain_code"],
        asset_type=AssetType(row["asset_type"]),
        asset_key=str(row["asset_key"]),
        table_ref=str(row["table_ref"]),
        column_name=row["column_name"],
        drift_kind=cast(DriftKind, raw_kind),
        status=cast(DriftStatus, raw_status),
        detail=str(row["detail"]),
        detected_at=row["detected_at"],
        resolved_at=row["resolved_at"],
    )


async def _upsert_drift_impacts_in_tx(
    conn: AsyncConnection,
    impacts: Sequence[DriftedAssetImpact],
) -> list[StoredDriftIssue]:
    """Upsert active incompatible drift rows idempotently using the partial unique index."""
    persisted: list[StoredDriftIssue] = []
    for impact in impacts:
        stmt = (
            pg_insert(semantic_drift_issues)
            .values(
                domain_code=impact.domain_code,
                asset_type=impact.asset_type.value,
                asset_key=impact.asset_key,
                table_ref=impact.table_ref,
                column_name=impact.column_name.casefold() if impact.column_name else None,
                drift_kind=impact.drift_kind,
                status="incompatible",
                detail=impact.detail,
                detected_at=func.now(),
                resolved_at=None,
            )
            .on_conflict_do_update(
                index_elements=[
                    semantic_drift_issues.c.asset_type,
                    semantic_drift_issues.c.asset_key,
                    semantic_drift_issues.c.table_ref,
                    text("LOWER(COALESCE(column_name, ''))"),
                ],
                index_where=text("status = 'incompatible'"),
                set_={
                    "domain_code": impact.domain_code,
                    "drift_kind": impact.drift_kind,
                    "detail": impact.detail,
                },
            )
            .returning(semantic_drift_issues)
        )
        row = (await conn.execute(stmt)).mappings().one()
        persisted.append(_row_to_drift_issue(row))
    return persisted


async def _load_all_active_releases_in_tx(conn: AsyncConnection) -> list[ReleaseSnapshot]:
    stmt = (
        select(semantic_domain_releases)
        .join(
            semantic_active_releases,
            and_(
                semantic_active_releases.c.domain_code == semantic_domain_releases.c.domain_code,
                semantic_active_releases.c.release_id == semantic_domain_releases.c.id,
            ),
        )
        .order_by(semantic_domain_releases.c.domain_code)
    )
    rows = (await conn.execute(stmt)).mappings().all()
    return [_row_to_release_snapshot(row) for row in rows]


async def _load_tracked_table_columns_in_tx(
    conn: AsyncConnection,
    table_refs: Sequence[str] | None = None,
) -> dict[str, tuple[PhysicalColumnInfo, ...] | None]:
    stmt = select(warehouse_table_states)
    if table_refs is not None:
        if not table_refs:
            return {}
        stmt = stmt.where(warehouse_table_states.c.table_ref.in_(table_refs))
    rows = (await conn.execute(stmt)).mappings().all()
    tracked: dict[str, tuple[PhysicalColumnInfo, ...] | None] = {}
    for row in rows:
        fp = str(row["schema_fingerprint"])
        if fp == "uninitialized":
            continue
        raw_cols = row["columns_snapshot"] or []
        if fp == "missing" or not raw_cols:
            tracked[str(row["table_ref"])] = None
        else:
            tracked[str(row["table_ref"])] = tuple(
                PhysicalColumnInfo.from_dict(item) for item in raw_cols
            )
    return tracked


def _impact_identity(
    asset_type: AssetType,
    asset_key: str,
    table_ref: str,
    column_name: str | None,
) -> tuple[AssetType, str, str, str]:
    return (asset_type, asset_key, table_ref, (column_name or "").casefold())


async def _reconcile_domain_release_drift_in_tx(
    conn: AsyncConnection,
    domain_code: str,
    package: ReleasePackage,
    *,
    prev_package: ReleasePackage | None,
    resolve_type_changes: bool,
) -> tuple[int, int]:
    """Reconcile active drift issues in-tx after publish() or rollback() updates active_release."""
    physical_refs = [table.table_ref for table in package.tables if table.view_sql is None]
    tracked_cols = await _load_tracked_table_columns_in_tx(conn, physical_refs)

    missing_events = detect_missing_release_columns(package, tracked_cols)
    missing_impacts = find_drifted_release_assets(package, missing_events)
    if missing_impacts:
        await _upsert_drift_impacts_in_tx(conn, missing_impacts)
    still_missing_ids = {
        _impact_identity(imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name)
        for imp in missing_impacts
    }

    domain_rows = (
        (
            await conn.execute(
                select(semantic_drift_issues).where(
                    semantic_drift_issues.c.status == "incompatible",
                    semantic_drift_issues.c.domain_code == domain_code,
                )
            )
        )
        .mappings()
        .all()
    )
    resolve_ids: list[int] = []
    for row in domain_rows:
        issue = _row_to_drift_issue(row)
        ident = _impact_identity(
            issue.asset_type, issue.asset_key, issue.table_ref, issue.column_name
        )
        if issue.drift_kind in ("table_missing", "column_dropped"):
            if ident not in still_missing_ids:
                resolve_ids.append(issue.id)
        else:
            synthetic = PhysicalColumnDrift(
                table_ref=issue.table_ref,
                drift_kind="column_type_changed",
                column_name=issue.column_name,
            )
            still_hits = {
                _impact_identity(imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name)
                for imp in find_drifted_release_assets(package, [synthetic])
            }
            if ident not in still_hits:
                resolve_ids.append(issue.id)
            elif resolve_type_changes and asset_definition_changed(
                issue.asset_type, issue.asset_key, prev_package, package
            ):
                resolve_ids.append(issue.id)

    # Check global (domain_code IS NULL) active issues to resolve any no longer hit or adapted.
    global_rows = (
        (
            await conn.execute(
                select(semantic_drift_issues).where(
                    semantic_drift_issues.c.status == "incompatible",
                    semantic_drift_issues.c.domain_code.is_(None),
                )
            )
        )
        .mappings()
        .all()
    )
    if global_rows:
        all_releases = await _load_all_active_releases_in_tx(conn)
        all_tracked = await _load_tracked_table_columns_in_tx(conn)
        global_missing_hits: set[tuple[AssetType, str, str, str]] = set()
        for snap in all_releases:
            ev = detect_missing_release_columns(snap.package, all_tracked)
            for imp in find_drifted_release_assets(snap.package, ev):
                if imp.domain_code is None:
                    global_missing_hits.add(
                        _impact_identity(
                            imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name
                        )
                    )
        for row in global_rows:
            issue = _row_to_drift_issue(row)
            ident = _impact_identity(
                issue.asset_type, issue.asset_key, issue.table_ref, issue.column_name
            )
            if issue.drift_kind in ("table_missing", "column_dropped"):
                if ident not in global_missing_hits:
                    resolve_ids.append(issue.id)
            else:
                if resolve_type_changes and asset_definition_changed(
                    issue.asset_type, issue.asset_key, prev_package, package
                ):
                    resolve_ids.append(issue.id)
                    continue
                synthetic = PhysicalColumnDrift(
                    table_ref=issue.table_ref,
                    drift_kind="column_type_changed",
                    column_name=issue.column_name,
                )
                any_hit = any(
                    ident
                    in {
                        _impact_identity(
                            imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name
                        )
                        for imp in find_drifted_release_assets(snap.package, [synthetic])
                    }
                    for snap in all_releases
                )
                if not any_hit:
                    resolve_ids.append(issue.id)

    if resolve_ids:
        await conn.execute(
            update(semantic_drift_issues)
            .where(semantic_drift_issues.c.id.in_(resolve_ids))
            .values(status="resolved", resolved_at=func.now())
        )
    return len(missing_impacts), len(resolve_ids)


class SemanticAssetStore:
    """Asynchronous SQLAlchemy Core repository for semantic assets and releases."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        embedder: EmbeddingClient | None = None,
    ) -> None:
        self._engine = engine
        self._embedder = embedder

    async def _sync_release_embeddings_post_commit(
        self,
        snapshot: ReleaseSnapshot,
    ) -> ReleaseSnapshot:
        """Run incremental embedding sync outside the publish/rollback DB transaction."""
        if self._embedder is None:
            sync_result = EmbeddingSyncResult(
                domain_code=snapshot.domain_code,
                status="skipped",
            )
            return replace(snapshot, embedding_sync=sync_result)
        try:
            sync_result = await sync_domain_embeddings(
                self._engine,
                snapshot.domain_code,
                snapshot.package,
                self._embedder,
                expected_release_id=snapshot.release_id,
            )
        except (EmbeddingError, SQLAlchemyError) as exc:
            sync_result = EmbeddingSyncResult(
                domain_code=snapshot.domain_code,
                status="failed",
                model_name=self._embedder.model_name,
                error=str(exc),
            )
        return replace(snapshot, embedding_sync=sync_result)

    async def upsert_asset(
        self,
        asset_type: AssetType,
        payload: Mapping[str, Any] | SemanticAsset,
        *,
        actor: str,
    ) -> StoredAsset:
        """Validate and upsert one asset by identity, preserving existing status on update."""
        cleaned_actor = _require_actor(actor)
        asset = validate_asset(asset_type, payload, ignore_extra=False)
        asset_key = compute_asset_key(asset)
        domain_code, table_ref = extract_scope_columns(asset)
        content = asset.model_dump(mode="json")

        stmt = (
            pg_insert(semantic_assets)
            .values(
                asset_type=asset_type.value,
                asset_key=asset_key,
                domain_code=domain_code,
                table_ref=table_ref,
                content=content,
                status="active",
                updated_by=cleaned_actor,
                updated_at=func.now(),
            )
            .on_conflict_do_update(
                index_elements=["asset_type", "asset_key"],
                set_={
                    "domain_code": domain_code,
                    "table_ref": table_ref,
                    "content": content,
                    "updated_by": cleaned_actor,
                    "updated_at": func.now(),
                },
            )
            .returning(semantic_assets)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_stored_asset(row)

    async def get_asset(
        self,
        asset_type: AssetType,
        asset_key: str,
        *,
        include_disabled: bool = True,
    ) -> StoredAsset | None:
        """Fetch one edit-area asset by (asset_type, asset_key)."""
        conditions = [
            semantic_assets.c.asset_type == asset_type.value,
            semantic_assets.c.asset_key == asset_key,
        ]
        if not include_disabled:
            conditions.append(semantic_assets.c.status == "active")
        stmt = select(semantic_assets).where(and_(*conditions))
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_stored_asset(row)

    async def list_assets(
        self,
        asset_type: AssetType,
        *,
        domain_code: str | None = None,
        table_ref: str | None = None,
        include_disabled: bool = False,
    ) -> list[StoredAsset]:
        """List assets by type with optional domain_code or table_ref filters."""
        conditions = [
            _JOIN_TYPE_PREDICATE
            if asset_type is AssetType.JOIN
            else semantic_assets.c.asset_type == asset_type.value
        ]
        if not include_disabled:
            conditions.append(semantic_assets.c.status == "active")
        if domain_code is not None:
            conditions.append(semantic_assets.c.domain_code == domain_code)
        if table_ref is not None:
            if asset_type is AssetType.JOIN:
                conditions.append(or_(_JOIN_LEFT_EXPR == table_ref, _JOIN_RIGHT_EXPR == table_ref))
            else:
                conditions.append(semantic_assets.c.table_ref == table_ref)

        stmt = (
            select(semantic_assets).where(and_(*conditions)).order_by(semantic_assets.c.asset_key)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_stored_asset(row) for row in rows]

    async def _set_asset_status(
        self,
        asset_type: AssetType,
        asset_key: str,
        *,
        status: AssetStatus,
        actor: str,
    ) -> StoredAsset:
        cleaned_actor = _require_actor(actor)
        stmt = (
            update(semantic_assets)
            .where(
                semantic_assets.c.asset_type == asset_type.value,
                semantic_assets.c.asset_key == asset_key,
            )
            .values(status=status, updated_by=cleaned_actor, updated_at=func.now())
            .returning(semantic_assets)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"asset not found: {asset_type.value}|{asset_key}")
        return _row_to_stored_asset(row)

    async def disable_asset(
        self,
        asset_type: AssetType,
        asset_key: str,
        *,
        actor: str,
    ) -> StoredAsset:
        """Mark an existing asset disabled; idempotent if already disabled."""
        return await self._set_asset_status(asset_type, asset_key, status="disabled", actor=actor)

    async def enable_asset(
        self,
        asset_type: AssetType,
        asset_key: str,
        *,
        actor: str,
    ) -> StoredAsset:
        """Mark an existing asset active; idempotent if already active."""
        return await self._set_asset_status(asset_type, asset_key, status="active", actor=actor)

    async def _fetch_domain_children(
        self,
        conn: AsyncConnection,
        domain_code: str,
        table_refs: Sequence[str],
        *,
        include_disabled: bool,
        include_disabled_tables: bool = False,
    ) -> list[AssetRecord]:
        stmts: list[Select[Any]] = []
        if table_refs:
            table_conds: list[ColumnElement[bool]] = [
                semantic_assets.c.asset_type == AssetType.TABLE.value,
                semantic_assets.c.table_ref.in_(table_refs),
            ]
            if not include_disabled and not include_disabled_tables:
                table_conds.append(semantic_assets.c.status == "active")
            detail_conds: list[ColumnElement[bool]] = [
                semantic_assets.c.asset_type.in_(
                    [AssetType.COLUMN.value, AssetType.VALUE_ANCHOR.value]
                ),
                semantic_assets.c.table_ref.in_(table_refs),
            ]
            join_conds: list[ColumnElement[bool] | TextClause] = [
                _JOIN_TYPE_PREDICATE,
                or_(
                    semantic_assets.c.domain_code.is_(None),
                    semantic_assets.c.domain_code == domain_code,
                ),
                _JOIN_LEFT_EXPR.in_(table_refs),
                _JOIN_RIGHT_EXPR.in_(table_refs),
            ]
            if not include_disabled:
                detail_conds.append(semantic_assets.c.status == "active")
                join_conds.append(semantic_assets.c.status == "active")
            stmts.extend(
                (
                    select(semantic_assets).where(and_(*table_conds)),
                    select(semantic_assets).where(and_(*detail_conds)),
                    select(semantic_assets).where(and_(*join_conds)),
                )
            )

        module_conds: list[ColumnElement[bool]] = [
            semantic_assets.c.asset_type.in_(
                [
                    AssetType.METRIC.value,
                    AssetType.RULE.value,
                    AssetType.VERIFIED_QUERY.value,
                ]
            ),
            semantic_assets.c.domain_code == domain_code,
        ]
        if not include_disabled:
            module_conds.append(semantic_assets.c.status == "active")
        stmts.append(select(semantic_assets).where(and_(*module_conds)))

        records: list[AssetRecord] = []
        for stmt in stmts:
            for row in (await conn.execute(stmt)).mappings().all():
                stored = _row_to_stored_asset(row)
                records.append(AssetRecord(asset=stored.asset, status=stored.status))
        return records

    async def _load_domain_records(
        self,
        conn: AsyncConnection,
        domain_code: str,
    ) -> list[AssetRecord]:
        domain_stmt = select(semantic_assets).where(
            semantic_assets.c.asset_type == AssetType.DOMAIN.value,
            semantic_assets.c.asset_key == domain_code,
        )
        domain_row = (await conn.execute(domain_stmt)).mappings().one_or_none()
        if domain_row is None:
            return []

        domain_stored = _row_to_stored_asset(domain_row)
        assert isinstance(domain_stored.asset, DomainAsset)
        domain_rec = AssetRecord(asset=domain_stored.asset, status=domain_stored.status)
        if domain_stored.status != "active":
            return [domain_rec]
        children = await self._fetch_domain_children(
            conn,
            domain_code,
            domain_stored.asset.table_refs,
            include_disabled=False,
            include_disabled_tables=True,
        )
        return [domain_rec, *children]

    async def _fetch_existing_records(
        self,
        conn: AsyncConnection,
        keys: Sequence[tuple[AssetType, str]],
    ) -> dict[tuple[AssetType, str], AssetRecord]:
        if not keys:
            return {}
        stmt = select(semantic_assets).where(
            tuple_(semantic_assets.c.asset_type, semantic_assets.c.asset_key).in_(
                [(atype.value, akey) for atype, akey in keys]
            )
        )
        rows = (await conn.execute(stmt)).mappings().all()
        existing: dict[tuple[AssetType, str], AssetRecord] = {}
        for row in rows:
            stored = _row_to_stored_asset(row)
            existing[(stored.asset_type, stored.asset_key)] = AssetRecord(
                asset=stored.asset,
                status=stored.status,
            )
        return existing

    async def lint_domain(self, domain_code: str) -> LintReport:
        """Run 4 pre-publish static lint checks read-only against a module."""
        async with self._engine.connect() as conn:
            records = await self._load_domain_records(conn, domain_code)
        return lint_domain_records(domain_code, records)

    async def analyze_impact(self, asset_type: AssetType, asset_key: str) -> ImpactReport:
        """Read-only downstream impact analysis scoped by existing B-tree indexes."""
        async with self._engine.connect() as conn:
            target_stmt = select(semantic_assets).where(
                semantic_assets.c.asset_type == asset_type.value,
                semantic_assets.c.asset_key == asset_key,
            )
            target_row = (await conn.execute(target_stmt)).mappings().one_or_none()
            if target_row is None:
                raise NotFoundError(f"asset not found: {asset_type.value}|{asset_key}")
            target_stored = _row_to_stored_asset(target_row)

            stmts: list[Select[Any]] = []
            if asset_type is AssetType.METRIC:
                stmts.append(
                    select(semantic_assets).where(
                        semantic_assets.c.status == "active",
                        semantic_assets.c.domain_code == target_stored.domain_code,
                        semantic_assets.c.asset_type.in_(
                            [AssetType.METRIC.value, AssetType.RULE.value]
                        ),
                    )
                )
            elif asset_type is AssetType.COLUMN:
                assert target_stored.table_ref is not None
                target_table = target_stored.table_ref
                stmts.extend(
                    (
                        select(semantic_assets).where(
                            semantic_assets.c.status == "active",
                            semantic_assets.c.asset_type.in_(
                                [AssetType.TABLE.value, AssetType.VALUE_ANCHOR.value]
                            ),
                            semantic_assets.c.table_ref == target_table,
                        ),
                        select(semantic_assets).where(
                            _JOIN_TYPE_PREDICATE,
                            semantic_assets.c.status == "active",
                            or_(
                                _JOIN_LEFT_EXPR == target_table,
                                _JOIN_RIGHT_EXPR == target_table,
                            ),
                        ),
                        select(semantic_assets).where(
                            semantic_assets.c.status == "active",
                            semantic_assets.c.asset_type.in_(
                                [AssetType.METRIC.value, AssetType.RULE.value]
                            ),
                        ),
                    )
                )
            elif asset_type is AssetType.TABLE:
                target_table = asset_key
                stmts.extend(
                    (
                        select(semantic_assets).where(
                            semantic_assets.c.status == "active",
                            semantic_assets.c.asset_type.in_(
                                [AssetType.COLUMN.value, AssetType.VALUE_ANCHOR.value]
                            ),
                            semantic_assets.c.table_ref == target_table,
                        ),
                        select(semantic_assets).where(
                            _JOIN_TYPE_PREDICATE,
                            semantic_assets.c.status == "active",
                            or_(
                                _JOIN_LEFT_EXPR == target_table,
                                _JOIN_RIGHT_EXPR == target_table,
                            ),
                        ),
                        select(semantic_assets).where(
                            semantic_assets.c.status == "active",
                            semantic_assets.c.asset_type.in_(
                                [
                                    AssetType.DOMAIN.value,
                                    AssetType.METRIC.value,
                                    AssetType.RULE.value,
                                    AssetType.VERIFIED_QUERY.value,
                                ]
                            ),
                        ),
                    )
                )

            records_by_key: dict[tuple[AssetType, str], AssetRecord] = {
                (target_stored.asset_type, target_stored.asset_key): AssetRecord(
                    asset=target_stored.asset,
                    status=target_stored.status,
                )
            }
            for stmt in stmts:
                for row in (await conn.execute(stmt)).mappings().all():
                    stored = _row_to_stored_asset(row)
                    records_by_key.setdefault(
                        (stored.asset_type, stored.asset_key),
                        AssetRecord(asset=stored.asset, status=stored.status),
                    )

        return analyze_impact_records(asset_type, asset_key, list(records_by_key.values()))

    async def import_yaml(
        self,
        source: Path | Sequence[YamlAssetItem],
        *,
        actor: str | None = None,
        dry_run: bool = False,
    ) -> ImportPlan:
        """Incrementally import semantic assets from YAML with optional dry-run preview."""
        items = load_yaml_assets(source) if isinstance(source, Path) else list(source)
        cleaned_actor: str | None = None if dry_run else _require_actor(actor or "")
        if not items:
            return ImportPlan()

        keys = [(item.asset_type, item.asset_key) for item in items]
        if dry_run:
            async with self._engine.connect() as conn:
                existing = await self._fetch_existing_records(conn, keys)
            return plan_yaml_import(items, existing)

        assert cleaned_actor is not None
        async with self._engine.begin() as conn:
            existing = await self._fetch_existing_records(conn, keys)
            plan = plan_yaml_import(items, existing)

            for item in plan.created:
                domain_code, table_ref = extract_scope_columns(item.asset)
                await conn.execute(
                    pg_insert(semantic_assets).values(
                        asset_type=item.asset_type.value,
                        asset_key=item.asset_key,
                        domain_code=domain_code,
                        table_ref=table_ref,
                        content=item.asset.model_dump(mode="json"),
                        status=item.status or "active",
                        updated_by=cleaned_actor,
                        updated_at=func.now(),
                    )
                )

            pending_updates: dict[tuple[AssetType, str], dict[str, Any]] = {}
            for diff in plan.updated:
                item = diff.item
                domain_code, table_ref = extract_scope_columns(item.asset)
                pending_updates[(item.asset_type, item.asset_key)] = {
                    "domain_code": domain_code,
                    "table_ref": table_ref,
                    "content": item.asset.model_dump(mode="json"),
                    "updated_by": cleaned_actor,
                    "updated_at": func.now(),
                }
            for sc in plan.status_changes:
                key = (sc.item.asset_type, sc.item.asset_key)
                values = pending_updates.setdefault(
                    key,
                    {
                        "updated_by": cleaned_actor,
                        "updated_at": func.now(),
                    },
                )
                values["status"] = sc.new_status

            for (asset_type, asset_key), values in pending_updates.items():
                await conn.execute(
                    update(semantic_assets)
                    .where(
                        semantic_assets.c.asset_type == asset_type.value,
                        semantic_assets.c.asset_key == asset_key,
                    )
                    .values(**values)
                )

        return plan

    async def export_domain_yaml(
        self,
        domain_code: str,
        *,
        include_disabled: bool = False,
    ) -> str:
        """Export one module's edit-area assets as a deterministic YAML string."""
        async with self._engine.connect() as conn:
            domain_stmt = select(semantic_assets).where(
                semantic_assets.c.asset_type == AssetType.DOMAIN.value,
                semantic_assets.c.asset_key == domain_code,
            )
            domain_row = (await conn.execute(domain_stmt)).mappings().one_or_none()
            if domain_row is None:
                raise NotFoundError(f"domain not found: {domain_code}")
            domain_stored = _row_to_stored_asset(domain_row)
            assert isinstance(domain_stored.asset, DomainAsset)
            if not include_disabled and domain_stored.status != "active":
                return dump_domain_yaml([], include_disabled=False)
            children = await self._fetch_domain_children(
                conn,
                domain_code,
                domain_stored.asset.table_refs,
                include_disabled=include_disabled,
            )
            records = [
                AssetRecord(asset=domain_stored.asset, status=domain_stored.status),
                *children,
            ]
        return dump_domain_yaml(records, include_disabled=include_disabled)

    async def publish(self, domain_code: str, *, actor: str) -> ReleaseSnapshot:
        """Lint and publish a module snapshot atomically under REPEATABLE READ isolation."""
        cleaned_actor = _require_actor(actor)
        try:
            async with self._engine.connect() as conn:
                await conn.execution_options(isolation_level="REPEATABLE READ")
                async with conn.begin():
                    records = await self._load_domain_records(conn, domain_code)
                    lint_report = lint_domain_records(domain_code, records)
                    if lint_report.has_errors:
                        raise PublishError(
                            f"无法发布模块 {domain_code}: 静态体检未通过",
                            issues=[issue.message for issue in lint_report.errors],
                        )
                    domain_asset = next(
                        (
                            rec.asset
                            for rec in records
                            if isinstance(rec.asset, DomainAsset) and rec.asset.code == domain_code
                        ),
                        None,
                    )
                    physical_types: dict[tuple[str, str], str] = {}
                    if domain_asset is not None and domain_asset.table_refs:
                        state_rows = (
                            (
                                await conn.execute(
                                    select(
                                        warehouse_table_states.c.table_ref,
                                        warehouse_table_states.c.columns_snapshot,
                                    ).where(
                                        warehouse_table_states.c.table_ref.in_(
                                            domain_asset.table_refs
                                        )
                                    )
                                )
                            )
                            .mappings()
                            .all()
                        )
                        for row in state_rows:
                            t_ref = str(row["table_ref"])
                            for raw_col in row["columns_snapshot"] or ():
                                if not isinstance(raw_col, Mapping):
                                    continue
                                col_name = str(raw_col.get("column_name") or "").strip()
                                data_type = str(raw_col.get("data_type") or "").strip()
                                if col_name and data_type:
                                    physical_types[(t_ref, col_name.casefold())] = data_type
                    package = build_release_package(
                        domain_code,
                        records,
                        physical_types=physical_types or None,
                    )
                    prev_rel_row = (
                        (
                            await conn.execute(
                                select(semantic_domain_releases.c.package)
                                .join(
                                    semantic_active_releases,
                                    and_(
                                        semantic_active_releases.c.domain_code
                                        == semantic_domain_releases.c.domain_code,
                                        semantic_active_releases.c.release_id
                                        == semantic_domain_releases.c.id,
                                    ),
                                )
                                .where(semantic_active_releases.c.domain_code == domain_code)
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    prev_package = (
                        parse_release_package(prev_rel_row["package"])
                        if prev_rel_row is not None
                        else None
                    )

                    max_ver_stmt = select(
                        func.coalesce(func.max(semantic_domain_releases.c.version), 0)
                    ).where(semantic_domain_releases.c.domain_code == domain_code)
                    next_version = int((await conn.scalar(max_ver_stmt)) or 0) + 1

                    insert_release = (
                        pg_insert(semantic_domain_releases)
                        .values(
                            domain_code=domain_code,
                            version=next_version,
                            package=package.model_dump(mode="json"),
                            published_by=cleaned_actor,
                            published_at=func.now(),
                        )
                        .returning(semantic_domain_releases)
                    )
                    release_row = (await conn.execute(insert_release)).mappings().one()

                    upsert_pointer = (
                        pg_insert(semantic_active_releases)
                        .values(
                            domain_code=domain_code,
                            release_id=release_row["id"],
                            updated_by=cleaned_actor,
                            updated_at=func.now(),
                        )
                        .on_conflict_do_update(
                            index_elements=["domain_code"],
                            set_={
                                "release_id": release_row["id"],
                                "updated_by": cleaned_actor,
                                "updated_at": func.now(),
                            },
                        )
                    )
                    await conn.execute(upsert_pointer)
                    await _reconcile_domain_release_drift_in_tx(
                        conn,
                        domain_code,
                        package,
                        prev_package=prev_package,
                        resolve_type_changes=True,
                    )
        except (IntegrityError, DBAPIError) as exc:
            if _is_concurrent_publish_conflict(exc):
                raise PublishError("并发发布冲突，请重试") from exc
            raise
        snapshot = _row_to_release_snapshot(release_row)
        return await self._sync_release_embeddings_post_commit(snapshot)

    async def rollback(self, domain_code: str, version: int, *, actor: str) -> ReleaseSnapshot:
        """Switch a module's active release pointer to an existing historical version."""
        cleaned_actor = _require_actor(actor)
        async with self._engine.begin() as conn:
            release_stmt = select(semantic_domain_releases).where(
                semantic_domain_releases.c.domain_code == domain_code,
                semantic_domain_releases.c.version == version,
            )
            release_row = (await conn.execute(release_stmt)).mappings().one_or_none()
            if release_row is None:
                raise NotFoundError(f"release not found: {domain_code} v{version}")

            upsert_pointer = (
                pg_insert(semantic_active_releases)
                .values(
                    domain_code=domain_code,
                    release_id=release_row["id"],
                    updated_by=cleaned_actor,
                    updated_at=func.now(),
                )
                .on_conflict_do_update(
                    index_elements=["domain_code"],
                    set_={
                        "release_id": release_row["id"],
                        "updated_by": cleaned_actor,
                        "updated_at": func.now(),
                    },
                )
            )
            await conn.execute(upsert_pointer)
            snapshot = _row_to_release_snapshot(release_row)
            await _reconcile_domain_release_drift_in_tx(
                conn,
                domain_code,
                snapshot.package,
                prev_package=None,
                resolve_type_changes=False,
            )
        return await self._sync_release_embeddings_post_commit(snapshot)

    async def sync_embeddings(
        self,
        domain_code: str,
        *,
        embedder: EmbeddingClient | None = None,
    ) -> EmbeddingSyncResult:
        """Incrementally sync semantic_embeddings for a module's active release."""
        active_embedder = embedder if embedder is not None else self._embedder
        if active_embedder is None:
            raise ConfigurationError("未配置 EmbeddingClient，无法执行向量同步")
        snapshot = await self.get_active_release(domain_code)
        if snapshot is None:
            raise NotFoundError(f"active release not found: {domain_code}")
        return await sync_domain_embeddings(
            self._engine,
            domain_code,
            snapshot.package,
            active_embedder,
            force_rebuild=False,
            expected_release_id=snapshot.release_id,
        )

    async def rebuild_embeddings(
        self,
        domain_code: str | None = None,
        *,
        embedder: EmbeddingClient | None = None,
    ) -> tuple[list[EmbeddingSyncResult], int]:
        """Force-rebuild embeddings for one active module or all published modules."""
        active_embedder = embedder if embedder is not None else self._embedder
        if active_embedder is None:
            raise ConfigurationError("未配置 EmbeddingClient，无法执行全量向量重建")
        if domain_code is not None:
            snapshot = await self.get_active_release(domain_code)
            if snapshot is None:
                raise NotFoundError(f"active release not found: {domain_code}")
            res = await sync_domain_embeddings(
                self._engine,
                domain_code,
                snapshot.package,
                active_embedder,
                force_rebuild=True,
                expected_release_id=snapshot.release_id,
            )
            return ([res], 0)
        return await rebuild_all_embeddings(self._engine, active_embedder)

    async def list_active_releases(self) -> list[ReleaseSnapshot]:
        """List all currently active published module snapshots ordered by domain_code."""
        async with self._engine.connect() as conn:
            return await _load_all_active_releases_in_tx(conn)

    async def get_active_release(self, domain_code: str) -> ReleaseSnapshot | None:
        """Read the currently active snapshot for a module, or None if never published."""
        stmt = (
            select(semantic_domain_releases)
            .join(
                semantic_active_releases,
                and_(
                    semantic_active_releases.c.domain_code
                    == semantic_domain_releases.c.domain_code,
                    semantic_active_releases.c.release_id == semantic_domain_releases.c.id,
                ),
            )
            .where(semantic_active_releases.c.domain_code == domain_code)
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_release_snapshot(row)

    async def get_release(self, domain_code: str, version: int) -> ReleaseSnapshot | None:
        """Read a specific historical snapshot by (domain_code, version), or None."""
        stmt = select(semantic_domain_releases).where(
            semantic_domain_releases.c.domain_code == domain_code,
            semantic_domain_releases.c.version == version,
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_release_snapshot(row)

    async def list_releases(self, domain_code: str) -> list[ReleaseSummary]:
        """List module release metadata newest-first without package bodies."""
        stmt = (
            select(
                semantic_domain_releases.c.id,
                semantic_domain_releases.c.domain_code,
                semantic_domain_releases.c.version,
                semantic_domain_releases.c.published_by,
                semantic_domain_releases.c.published_at,
                semantic_active_releases.c.release_id.label("active_release_id"),
            )
            .outerjoin(
                semantic_active_releases,
                and_(
                    semantic_active_releases.c.domain_code
                    == semantic_domain_releases.c.domain_code,
                    semantic_active_releases.c.release_id == semantic_domain_releases.c.id,
                ),
            )
            .where(semantic_domain_releases.c.domain_code == domain_code)
            .order_by(semantic_domain_releases.c.version.desc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [
            ReleaseSummary(
                release_id=int(row["id"]),
                domain_code=str(row["domain_code"]),
                version=int(row["version"]),
                published_by=str(row["published_by"]),
                published_at=row["published_at"],
                is_active=row["active_release_id"] is not None,
            )
            for row in rows
        ]
