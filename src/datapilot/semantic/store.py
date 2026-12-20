"""SQLAlchemy 2.0 Core PostgreSQL semantic catalog store, YAML governance, and drift checks."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter
from datapilot.db.tables import (
    semantic_columns,
    semantic_embeddings,
    semantic_fewshots,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    value_anchors,
)
from datapilot.semantic.drafter import DraftResult
from datapilot.semantic.models import (
    BusinessRule,
    CertifiedFewShot,
    ColumnCatalogEntry,
    EmbeddingCollection,
    EmbeddingProvider,
    MetricRoute,
    SemanticBundle,
    SemanticEmbeddingRecord,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
    compute_schema_fingerprint,
)

MAX_SEMANTIC_IMPORT_BYTES = 2 * 1024 * 1024


def _dump_filters(filters: Sequence[RowFilter]) -> list[dict[str, Any]]:
    return [flt.model_dump(mode="json") for flt in filters]


def _load_filters(raw: Any) -> tuple[RowFilter, ...]:
    if not raw:
        return ()
    return tuple(RowFilter.model_validate(item) for item in raw)


def row_to_column(row: Mapping[Any, Any]) -> ColumnCatalogEntry:
    """Convert a semantic_columns mapping row into a ColumnCatalogEntry."""
    return ColumnCatalogEntry(
        id=str(row["id"]),
        table_id=str(row["table_id"]),
        column_name=str(row["column_name"]),
        data_type=str(row["data_type"]),
        logical_type=LogicalDataType(str(row["logical_type"])),
        description=str(row["description"] or ""),
        synonyms=tuple(str(item) for item in (row["synonyms"] or ())),
        additivity=Additivity(str(row["additivity"])),
        is_nullable=bool(row["is_nullable"]),
        is_primary_key=bool(row["is_primary_key"]),
        is_partition_key=bool(row["is_partition_key"]),
        is_time_column=bool(row["is_time_column"]),
        is_pii=bool(row["is_pii"]),
        is_forbidden=bool(row["is_forbidden"]),
        distinct_ratio=float(row["distinct_ratio"]) if row["distinct_ratio"] is not None else None,
        date_format=str(row["date_format"]) if row["date_format"] is not None else None,
        sample_values=tuple(str(item) for item in (row["sample_values"] or ())),
        ordinal_position=int(row["ordinal_position"] or 0),
        status=row["status"],
    )


def row_to_table(
    row: Mapping[Any, Any], columns: Sequence[ColumnCatalogEntry] = ()
) -> TableCatalogEntry:
    """Convert a semantic_tables mapping row plus optional columns into a TableCatalogEntry."""
    return TableCatalogEntry(
        id=str(row["id"]),
        datasource_id=str(row["datasource_id"]),
        dialect=str(row["dialect"]),
        table_fqn=str(row["table_fqn"]),
        display_name=str(row["display_name"] or ""),
        description=str(row["description"] or ""),
        synonyms=tuple(str(item) for item in (row["synonyms"] or ())),
        table_role=row["table_role"],
        storage_model=str(row["storage_model"]) if row["storage_model"] is not None else None,
        primary_key=tuple(str(item) for item in (row["primary_key"] or ())),
        partition_column=(
            str(row["partition_column"]) if row["partition_column"] is not None else None
        ),
        partition_format=row["partition_format"],
        max_partition_span_days=(
            int(row["max_partition_span_days"])
            if row["max_partition_span_days"] is not None
            else None
        ),
        required_filters=_load_filters(row["required_filters"]),
        time_columns=tuple(str(item) for item in (row["time_columns"] or ())),
        row_count_estimate=(
            int(row["row_count_estimate"]) if row["row_count_estimate"] is not None else None
        ),
        schema_fingerprint=str(row["schema_fingerprint"] or ""),
        status=row["status"],
        semantic_version=str(row["semantic_version"] or "v1"),
        metadata_json=dict(row["metadata_json"] or {}),
        columns=tuple(columns),
    )


def row_to_term(row: Mapping[Any, Any]) -> SemanticTerm:
    """Convert a semantic_terms mapping row into a SemanticTerm."""
    return SemanticTerm(
        id=str(row["id"]),
        name=str(row["name"]),
        display_name=str(row["display_name"] or ""),
        description=str(row["description"] or ""),
        synonyms=tuple(str(item) for item in (row["synonyms"] or ())),
        related_tables=tuple(str(item) for item in (row["related_tables"] or ())),
        related_columns=tuple(str(item) for item in (row["related_columns"] or ())),
        domain=str(row["domain"]) if row["domain"] is not None else None,
        status=row["status"],
        semantic_version=str(row["semantic_version"] or "v1"),
    )


def row_to_metric(row: Mapping[Any, Any]) -> SemanticMetric:
    """Convert a semantic_metrics mapping row into a SemanticMetric."""
    raw_routes = row["routes"] or ()
    routes = tuple(MetricRoute.model_validate(item) for item in raw_routes)
    return SemanticMetric(
        id=str(row["id"]),
        name=str(row["name"]),
        display_name=str(row["display_name"] or ""),
        description=str(row["description"] or ""),
        synonyms=tuple(str(item) for item in (row["synonyms"] or ())),
        expression=str(row["expression"] or ""),
        additivity=Additivity(str(row["additivity"])),
        unit=str(row["unit"]) if row["unit"] is not None else None,
        routes=routes,
        required_dimensions=tuple(str(item) for item in (row["required_dimensions"] or ())),
        default_filters=_load_filters(row["default_filters"]),
        domain=str(row["domain"]) if row["domain"] is not None else None,
        status=row["status"],
        semantic_version=str(row["semantic_version"] or "v1"),
    )


def row_to_rule(row: Mapping[Any, Any]) -> BusinessRule:
    """Convert a semantic_rules mapping row into a BusinessRule."""
    return BusinessRule(
        id=str(row["id"]),
        rule_key=str(row["rule_key"]),
        name=str(row["name"]),
        description=str(row["description"] or ""),
        rule_type=str(row["rule_type"] or "general"),
        rule_body=str(row["rule_body"]),
        applies_to_tables=tuple(str(item) for item in (row["applies_to_tables"] or ())),
        applies_to_metrics=tuple(str(item) for item in (row["applies_to_metrics"] or ())),
        severity=row["severity"],
        status=row["status"],
        semantic_version=str(row["semantic_version"] or "v1"),
    )


def row_to_anchor(row: Mapping[Any, Any]) -> ValueAnchor:
    """Convert a value_anchors mapping row into a ValueAnchor."""
    return ValueAnchor(
        id=str(row["id"]),
        table_id=str(row["table_id"]),
        table_fqn=str(row["table_fqn"]),
        column_name=str(row["column_name"]),
        raw_value=str(row["raw_value"]),
        normalized_value=str(row["normalized_value"]),
        display_label=str(row["display_label"]) if row["display_label"] is not None else None,
        frequency=int(row["frequency"] or 0),
    )


def row_to_fewshot(row: Mapping[Any, Any]) -> CertifiedFewShot:
    """Convert a semantic_fewshots mapping row into a CertifiedFewShot."""
    return CertifiedFewShot(
        id=str(row["id"]),
        question=str(row["question"]),
        sql=str(row["sql"]),
        dialect=str(row["dialect"] or "mysql"),
        referenced_tables=tuple(str(item) for item in (row["referenced_tables"] or ())),
        referenced_metrics=tuple(str(item) for item in (row["referenced_metrics"] or ())),
        notes=str(row["notes"] or ""),
        status=row["status"],
        semantic_version=str(row["semantic_version"] or "v1"),
    )


def _metric_references_table(routes_json: Any, table_fqn: str) -> bool:
    target = table_fqn.strip().lower()
    if not routes_json:
        return False
    for route in routes_json:
        if isinstance(route, Mapping):
            fqn = str(route.get("table_fqn") or "").strip().lower()
            if fqn == target:
                return True
    return False


class SemanticStore:
    """Async SQLAlchemy 2.0 Core repository for semantic governance, bundles, and embeddings."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def _mark_affected_metrics_incompatible(
        self, conn: AsyncConnection, table_fqn: str, now: datetime
    ) -> list[dict[str, str]]:
        stmt = select(
            semantic_metrics.c.id,
            semantic_metrics.c.name,
            semantic_metrics.c.display_name,
            semantic_metrics.c.routes,
        ).where(semantic_metrics.c.status == "certified")
        rows = (await conn.execute(stmt)).mappings().all()
        matched = [row for row in rows if _metric_references_table(row["routes"], table_fqn)]
        if not matched:
            return []
        affected_ids = [str(row["id"]) for row in matched]
        upd = (
            update(semantic_metrics)
            .where(semantic_metrics.c.id.in_(affected_ids))
            .values(status="incompatible", updated_at=now)
        )
        await conn.execute(upd)
        return [
            {
                "id": str(row["id"]),
                "name": str(row["name"]),
                "display_name": str(row["display_name"] or row["name"]),
                "table_fqn": table_fqn,
            }
            for row in matched
        ]

    async def upsert_draft_result(self, draft: DraftResult) -> dict[str, int]:
        """Upsert drafted tables, columns, and anchors while preserving certified definitions."""
        now = datetime.now(UTC)
        tables_upserted = 0
        columns_upserted = 0
        anchors_upserted = 0
        drifted_tables = 0
        table_id_by_fqn: dict[str, str] = {}

        async with self._engine.begin() as conn:
            for tbl in draft.tables:
                existing_stmt = select(semantic_tables).where(
                    and_(
                        semantic_tables.c.datasource_id == tbl.datasource_id,
                        semantic_tables.c.table_fqn == tbl.table_fqn,
                    )
                )
                existing = (await conn.execute(existing_stmt)).mappings().one_or_none()
                if existing is None:
                    table_id = tbl.id or str(uuid.uuid4())
                    await conn.execute(
                        pg_insert(semantic_tables).values(
                            id=table_id,
                            datasource_id=tbl.datasource_id,
                            dialect=tbl.dialect,
                            table_fqn=tbl.table_fqn,
                            display_name=tbl.display_name,
                            description=tbl.description,
                            synonyms=list(tbl.synonyms),
                            table_role=tbl.table_role,
                            storage_model=tbl.storage_model,
                            primary_key=list(tbl.primary_key),
                            partition_column=tbl.partition_column,
                            partition_format=tbl.partition_format,
                            max_partition_span_days=tbl.max_partition_span_days,
                            required_filters=_dump_filters(tbl.required_filters),
                            time_columns=list(tbl.time_columns),
                            row_count_estimate=tbl.row_count_estimate,
                            schema_fingerprint=tbl.schema_fingerprint,
                            status="draft",
                            semantic_version=tbl.semantic_version,
                            metadata_json=dict(tbl.metadata_json),
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    table_id = str(existing["id"])
                    existing_status = str(existing["status"])
                    old_fp = str(existing["schema_fingerprint"] or "")
                    drifted = (
                        existing_status == "certified"
                        and bool(old_fp)
                        and bool(tbl.schema_fingerprint)
                        and old_fp != tbl.schema_fingerprint
                    )
                    if existing_status == "certified":
                        next_status = "incompatible" if drifted else "certified"
                        update_fields: dict[str, Any] = {
                            "dialect": tbl.dialect,
                            "storage_model": tbl.storage_model,
                            "primary_key": list(tbl.primary_key),
                            "partition_column": tbl.partition_column,
                            "partition_format": tbl.partition_format,
                            "time_columns": list(tbl.time_columns),
                            "row_count_estimate": tbl.row_count_estimate,
                            "schema_fingerprint": tbl.schema_fingerprint,
                            "status": next_status,
                            "updated_at": now,
                        }
                        if drifted:
                            drifted_tables += 1
                            await self._mark_affected_metrics_incompatible(conn, tbl.table_fqn, now)
                    else:
                        update_fields = {
                            "dialect": tbl.dialect,
                            "display_name": tbl.display_name,
                            "description": tbl.description,
                            "synonyms": list(tbl.synonyms),
                            "table_role": tbl.table_role,
                            "storage_model": tbl.storage_model,
                            "primary_key": list(tbl.primary_key),
                            "partition_column": tbl.partition_column,
                            "partition_format": tbl.partition_format,
                            "max_partition_span_days": tbl.max_partition_span_days,
                            "required_filters": _dump_filters(tbl.required_filters),
                            "time_columns": list(tbl.time_columns),
                            "row_count_estimate": tbl.row_count_estimate,
                            "schema_fingerprint": tbl.schema_fingerprint,
                            "status": "incompatible"
                            if existing_status == "incompatible"
                            else "draft",
                            "metadata_json": dict(tbl.metadata_json),
                            "updated_at": now,
                        }
                    await conn.execute(
                        update(semantic_tables)
                        .where(semantic_tables.c.id == table_id)
                        .values(**update_fields)
                    )

                table_id_by_fqn[tbl.table_fqn] = table_id
                tables_upserted += 1

                existing_cols_stmt = select(semantic_columns).where(
                    semantic_columns.c.table_id == table_id
                )
                existing_cols = {
                    str(row["column_name"]): row
                    for row in (await conn.execute(existing_cols_stmt)).mappings().all()
                }
            for col in tbl.columns:
                existing_col = existing_cols.get(col.column_name)
                if existing_col is None:
                    await conn.execute(
                        pg_insert(semantic_columns).values(
                            id=col.id or str(uuid.uuid4()),
                            table_id=table_id,
                            column_name=col.column_name,
                            data_type=col.data_type,
                            logical_type=col.logical_type.value,
                            description=col.description,
                            synonyms=list(col.synonyms),
                            additivity=col.additivity.value,
                            is_nullable=col.is_nullable,
                            is_primary_key=col.is_primary_key,
                            is_partition_key=col.is_partition_key,
                            is_time_column=col.is_time_column,
                            is_pii=col.is_pii,
                            is_forbidden=col.is_forbidden,
                            distinct_ratio=col.distinct_ratio,
                            date_format=col.date_format,
                            sample_values=list(col.sample_values),
                            ordinal_position=col.ordinal_position,
                            status="draft",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                elif str(existing_col["status"]) == "certified":
                    await conn.execute(
                        update(semantic_columns)
                        .where(semantic_columns.c.id == str(existing_col["id"]))
                        .values(
                            data_type=col.data_type,
                            is_nullable=col.is_nullable,
                            is_primary_key=col.is_primary_key,
                            is_partition_key=col.is_partition_key,
                            is_time_column=col.is_time_column,
                            is_pii=bool(existing_col["is_pii"]) or col.is_pii,
                            distinct_ratio=col.distinct_ratio,
                            date_format=col.date_format,
                            sample_values=list(col.sample_values),
                            ordinal_position=col.ordinal_position,
                            updated_at=now,
                        )
                    )
                else:
                    await conn.execute(
                        update(semantic_columns)
                        .where(semantic_columns.c.id == str(existing_col["id"]))
                        .values(
                            data_type=col.data_type,
                            logical_type=col.logical_type.value,
                            description=col.description,
                            synonyms=list(col.synonyms),
                            additivity=col.additivity.value,
                            is_nullable=col.is_nullable,
                            is_primary_key=col.is_primary_key,
                            is_partition_key=col.is_partition_key,
                            is_time_column=col.is_time_column,
                            is_pii=col.is_pii,
                            is_forbidden=col.is_forbidden,
                            distinct_ratio=col.distinct_ratio,
                            date_format=col.date_format,
                            sample_values=list(col.sample_values),
                            ordinal_position=col.ordinal_position,
                            status="draft",
                            updated_at=now,
                        )
                    )
                columns_upserted += 1

            for anchor in draft.anchors:
                resolved_table_id = table_id_by_fqn.get(anchor.table_fqn) or anchor.table_id
                if not resolved_table_id:
                    continue
                await conn.execute(
                    pg_insert(value_anchors)
                    .values(
                        id=anchor.id or str(uuid.uuid4()),
                        table_id=resolved_table_id,
                        table_fqn=anchor.table_fqn,
                        column_name=anchor.column_name,
                        raw_value=anchor.raw_value,
                        normalized_value=anchor.normalized_value,
                        display_label=anchor.display_label,
                        frequency=anchor.frequency,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            value_anchors.c.table_id,
                            value_anchors.c.column_name,
                            value_anchors.c.raw_value,
                        ],
                        set_={
                            "table_fqn": anchor.table_fqn,
                            "normalized_value": anchor.normalized_value,
                            "display_label": anchor.display_label,
                            "frequency": anchor.frequency,
                            "updated_at": now,
                        },
                    )
                )
                anchors_upserted += 1

        return {
            "tables_upserted": tables_upserted,
            "columns_upserted": columns_upserted,
            "anchors_upserted": anchors_upserted,
            "drifted_tables": drifted_tables,
        }

    async def import_bundle(self, bundle: SemanticBundle) -> dict[str, int]:
        """Upsert a complete domain-agnostic SemanticBundle into PostgreSQL."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            return await self._import_bundle_in_conn(conn, bundle, now)

    async def commit_draft_bundle(
        self,
        bundle: SemanticBundle,
        *,
        drifted_table_fqns: Collection[str] = (),
    ) -> tuple[dict[str, int], list[dict[str, str]]]:
        """Atomically persist reviewed tables/anchors and flag metrics on drifted tables."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            counts = await self._import_bundle_in_conn(conn, bundle, now, prune_columns=True)
            affected_by_id: dict[str, dict[str, str]] = {}
            for fqn in drifted_table_fqns:
                for item in await self._mark_affected_metrics_incompatible(conn, fqn, now):
                    affected_by_id.setdefault(item["id"], item)
        return counts, list(affected_by_id.values())

    async def _import_bundle_in_conn(
        self,
        conn: AsyncConnection,
        bundle: SemanticBundle,
        now: datetime,
        *,
        prune_columns: bool = False,
    ) -> dict[str, int]:
        counts = {
            "tables": 0,
            "columns": 0,
            "terms": 0,
            "metrics": 0,
            "rules": 0,
            "value_anchors": 0,
            "fewshots": 0,
        }
        table_id_by_fqn: dict[str, str] = {}

        for tbl in bundle.tables:
            fp = tbl.schema_fingerprint or (
                compute_schema_fingerprint(
                    [(col.column_name, col.data_type) for col in tbl.columns]
                )
                if tbl.columns
                else ""
            )
            table_vals: dict[str, Any] = {
                "id": tbl.id or str(uuid.uuid4()),
                "datasource_id": tbl.datasource_id,
                "dialect": tbl.dialect,
                "table_fqn": tbl.table_fqn,
                "display_name": tbl.display_name,
                "description": tbl.description,
                "synonyms": list(tbl.synonyms),
                "table_role": tbl.table_role,
                "storage_model": tbl.storage_model,
                "primary_key": list(tbl.primary_key),
                "partition_column": tbl.partition_column,
                "partition_format": tbl.partition_format,
                "max_partition_span_days": tbl.max_partition_span_days,
                "required_filters": _dump_filters(tbl.required_filters),
                "time_columns": list(tbl.time_columns),
                "row_count_estimate": tbl.row_count_estimate,
                "schema_fingerprint": fp,
                "status": tbl.status,
                "semantic_version": tbl.semantic_version or bundle.semantic_version,
                "metadata_json": dict(tbl.metadata_json),
                "created_at": now,
                "updated_at": now,
            }
            tbl_stmt = (
                pg_insert(semantic_tables)
                .values(**table_vals)
                .on_conflict_do_update(
                    index_elements=[
                        semantic_tables.c.datasource_id,
                        semantic_tables.c.table_fqn,
                    ],
                    set_={
                        k: v
                        for k, v in table_vals.items()
                        if k not in {"id", "datasource_id", "table_fqn", "created_at"}
                    },
                )
                .returning(semantic_tables.c.id)
            )
            table_id = str((await conn.execute(tbl_stmt)).scalar_one())
            table_id_by_fqn[tbl.table_fqn] = table_id
            counts["tables"] += 1

            if prune_columns:
                existing_cols = (
                    (
                        await conn.execute(
                            select(semantic_columns.c.id, semantic_columns.c.column_name).where(
                                semantic_columns.c.table_id == table_id
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                incoming_names = {col.column_name for col in tbl.columns}
                removed_col_ids = [
                    str(c["id"])
                    for c in existing_cols
                    if str(c["column_name"]) not in incoming_names
                ]
                if removed_col_ids:
                    await conn.execute(
                        delete(semantic_columns).where(semantic_columns.c.id.in_(removed_col_ids))
                    )
                    await conn.execute(
                        delete(semantic_embeddings).where(
                            and_(
                                semantic_embeddings.c.collection == "column",
                                semantic_embeddings.c.asset_id.in_(removed_col_ids),
                            )
                        )
                    )
            for col in tbl.columns:
                col_vals: dict[str, Any] = {
                    "id": col.id or str(uuid.uuid4()),
                    "table_id": table_id,
                    "column_name": col.column_name,
                    "data_type": col.data_type,
                    "logical_type": col.logical_type.value,
                    "description": col.description,
                    "synonyms": list(col.synonyms),
                    "additivity": col.additivity.value,
                    "is_nullable": col.is_nullable,
                    "is_primary_key": col.is_primary_key,
                    "is_partition_key": col.is_partition_key,
                    "is_time_column": col.is_time_column,
                    "is_pii": col.is_pii,
                    "is_forbidden": col.is_forbidden,
                    "distinct_ratio": col.distinct_ratio,
                    "date_format": col.date_format,
                    "sample_values": list(col.sample_values),
                    "ordinal_position": col.ordinal_position,
                    "status": col.status,
                    "created_at": now,
                    "updated_at": now,
                }
                await conn.execute(
                    pg_insert(semantic_columns)
                    .values(**col_vals)
                    .on_conflict_do_update(
                        index_elements=[
                            semantic_columns.c.table_id,
                            semantic_columns.c.column_name,
                        ],
                        set_={
                            k: v
                            for k, v in col_vals.items()
                            if k not in {"id", "table_id", "column_name", "created_at"}
                        },
                    )
                )
                counts["columns"] += 1

        for term in bundle.terms:
            term_vals: dict[str, Any] = {
                "id": term.id or str(uuid.uuid4()),
                "name": term.name,
                "display_name": term.display_name,
                "description": term.description,
                "synonyms": list(term.synonyms),
                "related_tables": list(term.related_tables),
                "related_columns": list(term.related_columns),
                "domain": term.domain,
                "status": term.status,
                "semantic_version": term.semantic_version or bundle.semantic_version,
                "created_at": now,
                "updated_at": now,
            }
            await conn.execute(
                pg_insert(semantic_terms)
                .values(**term_vals)
                .on_conflict_do_update(
                    index_elements=[semantic_terms.c.name],
                    set_={
                        k: v for k, v in term_vals.items() if k not in {"id", "name", "created_at"}
                    },
                )
            )
            counts["terms"] += 1

        for metric in bundle.metrics:
            metric_vals: dict[str, Any] = {
                "id": metric.id or str(uuid.uuid4()),
                "name": metric.name,
                "display_name": metric.display_name,
                "description": metric.description,
                "synonyms": list(metric.synonyms),
                "expression": metric.expression,
                "additivity": metric.additivity.value,
                "unit": metric.unit,
                "routes": [route.model_dump(mode="json") for route in metric.routes],
                "required_dimensions": list(metric.required_dimensions),
                "default_filters": _dump_filters(metric.default_filters),
                "domain": metric.domain,
                "status": metric.status,
                "semantic_version": metric.semantic_version or bundle.semantic_version,
                "created_at": now,
                "updated_at": now,
            }
            await conn.execute(
                pg_insert(semantic_metrics)
                .values(**metric_vals)
                .on_conflict_do_update(
                    index_elements=[semantic_metrics.c.name],
                    set_={
                        k: v
                        for k, v in metric_vals.items()
                        if k not in {"id", "name", "created_at"}
                    },
                )
            )
            counts["metrics"] += 1

        for rule in bundle.rules:
            rule_vals: dict[str, Any] = {
                "id": rule.id or str(uuid.uuid4()),
                "rule_key": rule.rule_key,
                "name": rule.name,
                "description": rule.description,
                "rule_type": rule.rule_type,
                "rule_body": rule.rule_body,
                "applies_to_tables": list(rule.applies_to_tables),
                "applies_to_metrics": list(rule.applies_to_metrics),
                "severity": rule.severity,
                "status": rule.status,
                "semantic_version": rule.semantic_version or bundle.semantic_version,
                "created_at": now,
                "updated_at": now,
            }
            await conn.execute(
                pg_insert(semantic_rules)
                .values(**rule_vals)
                .on_conflict_do_update(
                    index_elements=[semantic_rules.c.rule_key],
                    set_={
                        k: v
                        for k, v in rule_vals.items()
                        if k not in {"id", "rule_key", "created_at"}
                    },
                )
            )
            counts["rules"] += 1

        for anchor in bundle.value_anchors:
            resolved_tid = table_id_by_fqn.get(anchor.table_fqn) or anchor.table_id
            if not resolved_tid:
                lookup = (
                    select(semantic_tables.c.id)
                    .where(semantic_tables.c.table_fqn == anchor.table_fqn)
                    .limit(1)
                )
                found = (await conn.execute(lookup)).scalar_one_or_none()
                if found is None:
                    raise RecoverableToolError(
                        "ANCHOR_TABLE_NOT_FOUND",
                        f"ValueAnchor references unknown table '{anchor.table_fqn}'.",
                    )
                resolved_tid = str(found)
                table_id_by_fqn[anchor.table_fqn] = resolved_tid
            await conn.execute(
                pg_insert(value_anchors)
                .values(
                    id=anchor.id or str(uuid.uuid4()),
                    table_id=resolved_tid,
                    table_fqn=anchor.table_fqn,
                    column_name=anchor.column_name,
                    raw_value=anchor.raw_value,
                    normalized_value=anchor.normalized_value,
                    display_label=anchor.display_label,
                    frequency=anchor.frequency,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[
                        value_anchors.c.table_id,
                        value_anchors.c.column_name,
                        value_anchors.c.raw_value,
                    ],
                    set_={
                        "table_fqn": anchor.table_fqn,
                        "normalized_value": anchor.normalized_value,
                        "display_label": anchor.display_label,
                        "frequency": anchor.frequency,
                        "updated_at": now,
                    },
                )
            )
            counts["value_anchors"] += 1

        for shot in bundle.fewshots:
            shot_id = shot.id
            if not shot_id:
                existing_shot = (
                    await conn.execute(
                        select(semantic_fewshots.c.id)
                        .where(
                            and_(
                                semantic_fewshots.c.question == shot.question,
                                semantic_fewshots.c.dialect == shot.dialect,
                            )
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                shot_id = str(existing_shot) if existing_shot is not None else str(uuid.uuid4())
            shot_vals: dict[str, Any] = {
                "id": shot_id,
                "question": shot.question,
                "sql": shot.sql,
                "dialect": shot.dialect,
                "referenced_tables": list(shot.referenced_tables),
                "referenced_metrics": list(shot.referenced_metrics),
                "notes": shot.notes,
                "status": shot.status,
                "semantic_version": shot.semantic_version or bundle.semantic_version,
                "created_at": now,
                "updated_at": now,
            }
            await conn.execute(
                pg_insert(semantic_fewshots)
                .values(**shot_vals)
                .on_conflict_do_update(
                    index_elements=[semantic_fewshots.c.id],
                    set_={k: v for k, v in shot_vals.items() if k not in {"id", "created_at"}},
                )
            )
            counts["fewshots"] += 1

        return counts

    async def import_yaml(self, yaml_text: str) -> dict[str, int]:
        """Parse and validate a YAML semantic bundle safely and import it into PostgreSQL."""
        bundle, _warnings = parse_semantic_bundle_payload(yaml_text)
        return await self.import_bundle(bundle)

    async def export_bundle(
        self,
        *,
        datasource_id: str | None = None,
        domain: str | None = None,
    ) -> SemanticBundle:
        """Export semantic catalog tables, columns, glossary, metrics, rules, events, and shots."""
        norm_domain = domain.strip().lower() if domain and domain.strip() else None
        async with self._engine.connect() as conn:
            tbl_stmt = select(semantic_tables).order_by(semantic_tables.c.table_fqn.asc())
            if datasource_id is not None:
                tbl_stmt = tbl_stmt.where(semantic_tables.c.datasource_id == datasource_id)
            tbl_rows = (await conn.execute(tbl_stmt)).mappings().all()
            if norm_domain is not None:
                tbl_rows = [
                    r
                    for r in tbl_rows
                    if str((r["metadata_json"] or {}).get("domain") or "").strip().lower()
                    == norm_domain
                ]

            table_ids = [str(row["id"]) for row in tbl_rows]
            table_fqns = {str(row["table_fqn"]) for row in tbl_rows}
            cols_by_table: dict[str, list[ColumnCatalogEntry]] = {tid: [] for tid in table_ids}
            if table_ids:
                col_stmt = (
                    select(semantic_columns)
                    .where(semantic_columns.c.table_id.in_(table_ids))
                    .order_by(
                        semantic_columns.c.ordinal_position.asc(),
                        semantic_columns.c.column_name.asc(),
                    )
                )
                for crow in (await conn.execute(col_stmt)).mappings().all():
                    cols_by_table[str(crow["table_id"])].append(row_to_column(crow))

            tables = tuple(
                row_to_table(row, cols_by_table.get(str(row["id"]), ())) for row in tbl_rows
            )

            anchor_stmt = select(value_anchors).order_by(
                value_anchors.c.table_fqn.asc(),
                value_anchors.c.column_name.asc(),
                value_anchors.c.frequency.desc(),
            )
            anchor_rows: Sequence[Mapping[Any, Any]] = ()
            if datasource_id is not None or norm_domain is not None:
                if table_ids:
                    anchor_stmt = anchor_stmt.where(value_anchors.c.table_id.in_(table_ids))
                    anchor_rows = (await conn.execute(anchor_stmt)).mappings().all()
            else:
                anchor_rows = (await conn.execute(anchor_stmt)).mappings().all()
            anchors = tuple(row_to_anchor(row) for row in anchor_rows)

            term_rows = (
                (await conn.execute(select(semantic_terms).order_by(semantic_terms.c.name.asc())))
                .mappings()
                .all()
            )
            metric_rows = (
                (
                    await conn.execute(
                        select(semantic_metrics).order_by(semantic_metrics.c.name.asc())
                    )
                )
                .mappings()
                .all()
            )
            rule_rows = (
                (
                    await conn.execute(
                        select(semantic_rules).order_by(semantic_rules.c.rule_key.asc())
                    )
                )
                .mappings()
                .all()
            )
            shot_rows = (
                (
                    await conn.execute(
                        select(semantic_fewshots).order_by(semantic_fewshots.c.id.asc())
                    )
                )
                .mappings()
                .all()
            )

        terms_list = [row_to_term(row) for row in term_rows]
        metrics_list = [row_to_metric(row) for row in metric_rows]
        rules_list = [row_to_rule(row) for row in rule_rows]
        shots_list = [row_to_fewshot(row) for row in shot_rows]

        if norm_domain is not None:
            terms_list = [t for t in terms_list if (t.domain or "").strip().lower() == norm_domain]
            metrics_list = [
                m for m in metrics_list if (m.domain or "").strip().lower() == norm_domain
            ]
            rules_list = [
                r
                for r in rules_list
                if not r.applies_to_tables or any(t in table_fqns for t in r.applies_to_tables)
            ]
            shots_list = [
                s for s in shots_list if any(t in table_fqns for t in s.referenced_tables)
            ]

        return SemanticBundle(
            tables=tables,
            terms=tuple(terms_list),
            metrics=tuple(metrics_list),
            rules=tuple(rules_list),
            value_anchors=anchors,
            fewshots=tuple(shots_list),
        )

    async def export_yaml(
        self,
        *,
        datasource_id: str | None = None,
        domain: str | None = None,
    ) -> str:
        """Export the semantic catalog as a portable YAML document."""
        bundle = await self.export_bundle(datasource_id=datasource_id, domain=domain)
        return yaml.safe_dump(
            bundle.model_dump(mode="json"),
            sort_keys=False,
            allow_unicode=True,
        )

    async def certify_table(self, table_id: str) -> bool:
        """Promote a semantic table and its draft columns to certified status."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            res = await conn.execute(
                update(semantic_tables)
                .where(semantic_tables.c.id == table_id)
                .values(status="certified", updated_at=now)
            )
            if (res.rowcount or 0) == 0:
                return False
            await conn.execute(
                update(semantic_columns)
                .where(
                    and_(
                        semantic_columns.c.table_id == table_id,
                        semantic_columns.c.status == "draft",
                    )
                )
                .values(status="certified", updated_at=now)
            )
        return True

    async def certify_metric(self, metric_name: str) -> bool:
        """Promote a semantic metric to certified status by unique name."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            res = await conn.execute(
                update(semantic_metrics)
                .where(semantic_metrics.c.name == metric_name)
                .values(status="certified", updated_at=now)
            )
        return (res.rowcount or 0) > 0

    async def upsert_embeddings(self, records: Sequence[SemanticEmbeddingRecord]) -> int:
        """Upsert vector embeddings into semantic_embeddings keyed by (collection, asset, model)."""
        if not records:
            return 0
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            for rec in records:
                stmt = (
                    pg_insert(semantic_embeddings)
                    .values(
                        id=str(uuid.uuid4()),
                        collection=rec.collection,
                        asset_id=rec.asset_id,
                        parent_table_id=rec.parent_table_id,
                        model_name=rec.model_name,
                        dimensions=rec.dimensions,
                        content_hash=rec.content_hash,
                        source_text=rec.source_text,
                        embedding=list(rec.embedding),
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            semantic_embeddings.c.collection,
                            semantic_embeddings.c.asset_id,
                            semantic_embeddings.c.model_name,
                        ],
                        set_={
                            "parent_table_id": rec.parent_table_id,
                            "dimensions": rec.dimensions,
                            "content_hash": rec.content_hash,
                            "source_text": rec.source_text,
                            "embedding": list(rec.embedding),
                            "updated_at": now,
                        },
                    )
                )
                await conn.execute(stmt)
        return len(records)

    # ------------------------------------------------------------------
    # Single-Entity Governance CRUD & Delta-Hashed Embedding Rebuild
    # ------------------------------------------------------------------

    async def get_table(self, table_id: str) -> TableCatalogEntry | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(semantic_tables).where(semantic_tables.c.id == table_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            col_rows = (
                (
                    await conn.execute(
                        select(semantic_columns)
                        .where(semantic_columns.c.table_id == table_id)
                        .order_by(
                            semantic_columns.c.ordinal_position.asc(),
                            semantic_columns.c.column_name.asc(),
                        )
                    )
                )
                .mappings()
                .all()
            )
        return row_to_table(row, [row_to_column(c) for c in col_rows])

    async def get_table_by_fqn(
        self, datasource_id: str, table_fqn: str
    ) -> TableCatalogEntry | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(semantic_tables).where(
                            and_(
                                semantic_tables.c.datasource_id == datasource_id,
                                semantic_tables.c.table_fqn == table_fqn,
                            )
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            table_id = str(row["id"])
            col_rows = (
                (
                    await conn.execute(
                        select(semantic_columns)
                        .where(semantic_columns.c.table_id == table_id)
                        .order_by(
                            semantic_columns.c.ordinal_position.asc(),
                            semantic_columns.c.column_name.asc(),
                        )
                    )
                )
                .mappings()
                .all()
            )
        return row_to_table(row, [row_to_column(c) for c in col_rows])

    async def get_metric_by_name(self, name: str) -> SemanticMetric | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(semantic_metrics).where(semantic_metrics.c.name == name)
                    )
                )
                .mappings()
                .one_or_none()
            )
        return row_to_metric(row) if row is not None else None

    async def get_term_by_name(self, name: str) -> SemanticTerm | None:
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(select(semantic_terms).where(semantic_terms.c.name == name)))
                .mappings()
                .one_or_none()
            )
        return row_to_term(row) if row is not None else None

    async def get_rule_by_key(self, rule_key: str) -> BusinessRule | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(semantic_rules).where(semantic_rules.c.rule_key == rule_key)
                    )
                )
                .mappings()
                .one_or_none()
            )
        return row_to_rule(row) if row is not None else None

    async def get_fewshot_by_key(self, question: str, dialect: str) -> CertifiedFewShot | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(semantic_fewshots)
                        .where(
                            and_(
                                semantic_fewshots.c.question == question,
                                semantic_fewshots.c.dialect == dialect,
                            )
                        )
                        .limit(1)
                    )
                )
                .mappings()
                .one_or_none()
            )
        return row_to_fewshot(row) if row is not None else None

    async def get_value_anchor_by_key(
        self, table_fqn: str, column_name: str, raw_value: str
    ) -> ValueAnchor | None:
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(value_anchors)
                        .where(
                            and_(
                                value_anchors.c.table_fqn == table_fqn,
                                value_anchors.c.column_name == column_name,
                                value_anchors.c.raw_value == raw_value,
                            )
                        )
                        .limit(1)
                    )
                )
                .mappings()
                .one_or_none()
            )
        return row_to_anchor(row) if row is not None else None

    async def update_table_by_id(
        self, table_id: str, tbl: TableCatalogEntry
    ) -> TableCatalogEntry | None:
        """Update a semantic table by ID, removing deleted columns and purging stale embeddings."""
        now = datetime.now(UTC)
        fp = tbl.schema_fingerprint or (
            compute_schema_fingerprint([(col.column_name, col.data_type) for col in tbl.columns])
            if tbl.columns
            else ""
        )
        try:
            async with self._engine.begin() as conn:
                exists = (
                    await conn.execute(
                        select(semantic_tables.c.id).where(semantic_tables.c.id == table_id)
                    )
                ).scalar_one_or_none()
                if exists is None:
                    return None
                await conn.execute(
                    update(semantic_tables)
                    .where(semantic_tables.c.id == table_id)
                    .values(
                        datasource_id=tbl.datasource_id,
                        dialect=tbl.dialect,
                        table_fqn=tbl.table_fqn,
                        display_name=tbl.display_name,
                        description=tbl.description,
                        synonyms=list(tbl.synonyms),
                        table_role=tbl.table_role,
                        storage_model=tbl.storage_model,
                        primary_key=list(tbl.primary_key),
                        partition_column=tbl.partition_column,
                        partition_format=tbl.partition_format,
                        max_partition_span_days=tbl.max_partition_span_days,
                        required_filters=_dump_filters(tbl.required_filters),
                        time_columns=list(tbl.time_columns),
                        row_count_estimate=tbl.row_count_estimate,
                        schema_fingerprint=fp,
                        status=tbl.status,
                        semantic_version=tbl.semantic_version,
                        metadata_json=dict(tbl.metadata_json),
                        updated_at=now,
                    )
                )
                existing_cols = (
                    (
                        await conn.execute(
                            select(semantic_columns.c.id, semantic_columns.c.column_name).where(
                                semantic_columns.c.table_id == table_id
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                incoming_names = {col.column_name for col in tbl.columns}
                removed_col_ids = [
                    str(c["id"])
                    for c in existing_cols
                    if str(c["column_name"]) not in incoming_names
                ]
                if removed_col_ids:
                    await conn.execute(
                        delete(semantic_columns).where(semantic_columns.c.id.in_(removed_col_ids))
                    )
                    await conn.execute(
                        delete(semantic_embeddings).where(
                            and_(
                                semantic_embeddings.c.collection == "column",
                                semantic_embeddings.c.asset_id.in_(removed_col_ids),
                            )
                        )
                    )
            for col in tbl.columns:
                col_vals: dict[str, Any] = {
                    "id": col.id or str(uuid.uuid4()),
                    "table_id": table_id,
                    "column_name": col.column_name,
                    "data_type": col.data_type,
                    "logical_type": col.logical_type.value,
                    "description": col.description,
                    "synonyms": list(col.synonyms),
                    "additivity": col.additivity.value,
                    "is_nullable": col.is_nullable,
                    "is_primary_key": col.is_primary_key,
                    "is_partition_key": col.is_partition_key,
                    "is_time_column": col.is_time_column,
                    "is_pii": col.is_pii,
                    "is_forbidden": col.is_forbidden,
                    "distinct_ratio": col.distinct_ratio,
                    "date_format": col.date_format,
                    "sample_values": list(col.sample_values),
                    "ordinal_position": col.ordinal_position,
                    "status": col.status,
                    "created_at": now,
                    "updated_at": now,
                }
                await conn.execute(
                    pg_insert(semantic_columns)
                    .values(**col_vals)
                    .on_conflict_do_update(
                        index_elements=[
                            semantic_columns.c.table_id,
                            semantic_columns.c.column_name,
                        ],
                        set_={
                            k: v
                            for k, v in col_vals.items()
                            if k not in {"id", "table_id", "column_name", "created_at"}
                        },
                    )
                )
        except IntegrityError as exc:
            raise RecoverableToolError(
                "SEMANTIC_TABLE_CONFLICT",
                f"Table '{tbl.table_fqn}' already exists in datasource '{tbl.datasource_id}'.",
            ) from exc
        return await self.get_table(table_id)

    async def delete_table(self, table_id: str) -> bool:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(semantic_embeddings).where(
                    or_(
                        and_(
                            semantic_embeddings.c.collection == "table",
                            semantic_embeddings.c.asset_id == table_id,
                        ),
                        semantic_embeddings.c.parent_table_id == table_id,
                    )
                )
            )
            res = await conn.execute(
                delete(semantic_tables).where(semantic_tables.c.id == table_id)
            )
        return (res.rowcount or 0) > 0

    async def delete_metric(self, metric_id: str) -> bool:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(semantic_embeddings).where(
                    and_(
                        semantic_embeddings.c.collection == "metric",
                        semantic_embeddings.c.asset_id == metric_id,
                    )
                )
            )
            res = await conn.execute(
                delete(semantic_metrics).where(semantic_metrics.c.id == metric_id)
            )
        return (res.rowcount or 0) > 0

    async def delete_term(self, term_id: str) -> bool:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(semantic_embeddings).where(
                    and_(
                        semantic_embeddings.c.collection == "term",
                        semantic_embeddings.c.asset_id == term_id,
                    )
                )
            )
            res = await conn.execute(delete(semantic_terms).where(semantic_terms.c.id == term_id))
        return (res.rowcount or 0) > 0

    async def delete_rule(self, rule_id: str) -> bool:
        async with self._engine.begin() as conn:
            res = await conn.execute(delete(semantic_rules).where(semantic_rules.c.id == rule_id))
        return (res.rowcount or 0) > 0

    async def delete_fewshot(self, fewshot_id: str) -> bool:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(semantic_embeddings).where(
                    and_(
                        semantic_embeddings.c.collection == "fewshot",
                        semantic_embeddings.c.asset_id == fewshot_id,
                    )
                )
            )
            res = await conn.execute(
                delete(semantic_fewshots).where(semantic_fewshots.c.id == fewshot_id)
            )
        return (res.rowcount or 0) > 0

    async def delete_value_anchor(self, anchor_id: str) -> bool:
        async with self._engine.begin() as conn:
            res = await conn.execute(delete(value_anchors).where(value_anchors.c.id == anchor_id))
        return (res.rowcount or 0) > 0

    async def rebuild_embeddings(
        self,
        embedder: EmbeddingProvider,
        *,
        model_name: str,
        batch_size: int = 32,
    ) -> dict[str, Any]:
        """Batch-embed active semantic assets skipping unchanged SHA-256 content hashes."""
        if not embedder.is_embed_configured:
            raise FailClosedError(
                "EMBED_NOT_CONFIGURED",
                "Embedding 模型未启用，请先在「模型配置」中配置并启用 Embed 模型。",
            )
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1.")

        bundle = await self.export_bundle()
        candidates: list[tuple[EmbeddingCollection, str, str | None, str, str]] = []

        def _add(
            collection: EmbeddingCollection,
            asset_id: str,
            parent_table_id: str | None,
            parts: Sequence[str],
        ) -> None:
            text_val = " | ".join(p.strip() for p in parts if p and p.strip())
            if not asset_id or not text_val:
                return
            digest = hashlib.sha256(text_val.encode("utf-8")).hexdigest()
            candidates.append((collection, asset_id, parent_table_id, text_val, digest))

        for tbl in bundle.tables:
            if tbl.status == "deprecated":
                continue
            domain_tag = str(tbl.metadata_json.get("domain") or "")
            _add(
                "table",
                tbl.id,
                tbl.id,
                [
                    tbl.table_fqn,
                    tbl.display_name,
                    domain_tag,
                    ", ".join(tbl.synonyms),
                    tbl.description,
                ],
            )
            for col in tbl.columns:
                if col.status == "deprecated" or col.is_forbidden:
                    continue
                _add(
                    "column",
                    col.id,
                    tbl.id,
                    [
                        f"{tbl.table_fqn}.{col.column_name}",
                        col.data_type,
                        ", ".join(col.synonyms),
                        col.description,
                    ],
                )
        for term in bundle.terms:
            if term.status == "deprecated":
                continue
            _add(
                "term",
                term.id,
                None,
                [
                    term.name,
                    term.display_name,
                    term.domain or "",
                    ", ".join(term.synonyms),
                    term.description,
                ],
            )
        for metric in bundle.metrics:
            if metric.status == "deprecated":
                continue
            _add(
                "metric",
                metric.id,
                None,
                [
                    metric.name,
                    metric.display_name,
                    metric.domain or "",
                    ", ".join(metric.synonyms),
                    metric.description,
                    metric.expression,
                ],
            )
        for shot in bundle.fewshots:
            if shot.status == "deprecated":
                continue
            _add(
                "fewshot",
                shot.id,
                None,
                [shot.question, shot.notes, ", ".join(shot.referenced_tables)],
            )

        existing_hashes: dict[tuple[str, str], str] = {}
        async with self._engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(
                            semantic_embeddings.c.collection,
                            semantic_embeddings.c.asset_id,
                            semantic_embeddings.c.content_hash,
                        ).where(semantic_embeddings.c.model_name == model_name)
                    )
                )
                .mappings()
                .all()
            )
            for r in rows:
                existing_hashes[(str(r["collection"]), str(r["asset_id"]))] = str(
                    r["content_hash"] or ""
                )

        # Purge stale embeddings (deleted/deprecated assets or columns marked is_forbidden=True).
        active_keys = {(item[0], item[1]) for item in candidates}
        stale_keys = [key for key in existing_hashes if key not in active_keys]
        if stale_keys:
            async with self._engine.begin() as conn:
                for coll_key, stale_aid in stale_keys:
                    await conn.execute(
                        delete(semantic_embeddings).where(
                            and_(
                                semantic_embeddings.c.model_name == model_name,
                                semantic_embeddings.c.collection == coll_key,
                                semantic_embeddings.c.asset_id == stale_aid,
                            )
                        )
                    )

        to_embed: list[tuple[EmbeddingCollection, str, str | None, str, str]] = []
        skipped = 0
        for item in candidates:
            coll, aid, _ptid, _txt, chash = item
            if existing_hashes.get((coll, aid)) == chash:
                skipped += 1
            else:
                to_embed.append(item)

        indexed = 0
        dimensions = 0
        for start_idx in range(0, len(to_embed), batch_size):
            batch = to_embed[start_idx : start_idx + batch_size]
            vectors = await embedder.embed_if_configured([item[3] for item in batch])
            if vectors is None or len(vectors) != len(batch):
                raise FailClosedError(
                    "EMBED_BATCH_FAILED",
                    "Embedding provider returned an unexpected vector count.",
                )
            records: list[SemanticEmbeddingRecord] = []
            for (coll, aid, ptid, src_text, chash), vec in zip(batch, vectors, strict=True):
                dimensions = len(vec)
                records.append(
                    SemanticEmbeddingRecord(
                        collection=coll,
                        asset_id=aid,
                        parent_table_id=ptid,
                        model_name=model_name,
                        dimensions=dimensions,
                        source_text=src_text,
                        embedding=tuple(float(x) for x in vec),
                        content_hash=chash,
                    )
                )
            indexed += await self.upsert_embeddings(records)

        return {
            "model_name": model_name,
            "dimensions": dimensions,
            "indexed": indexed,
            "skipped": skipped,
            "total": len(candidates),
        }


def parse_semantic_bundle_payload(
    raw_text: str,
    *,
    datasource_lookup: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[SemanticBundle, list[str]]:
    """Parse YAML/JSON semantic bundle with optional top-level datasource/domain shortcuts."""
    if len(raw_text.encode("utf-8")) > MAX_SEMANTIC_IMPORT_BYTES:
        raise RecoverableToolError(
            "SEMANTIC_IMPORT_TOO_LARGE",
            "Semantic bundle exceeds the 2 MB upload size limit.",
        )
    try:
        loaded = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise RecoverableToolError(
            "INVALID_SEMANTIC_YAML", f"Failed to parse semantic YAML/JSON: {exc}"
        ) from exc
    if not isinstance(loaded, Mapping):
        raise RecoverableToolError(
            "INVALID_SEMANTIC_YAML", "Semantic YAML/JSON root document must be a mapping."
        )

    data: dict[str, Any] = dict(loaded)
    warnings: list[str] = []
    # Support optional convenience headers ("version", "datasource", "domain").
    if "version" in data and "semantic_version" not in data:
        data["semantic_version"] = str(data.pop("version"))
    else:
        data.pop("version", None)

    top_ds = str(data.pop("datasource", "") or "").strip()
    top_domain = str(data.pop("domain", "") or "").strip()

    def _resolve_ds(ds_ref: str) -> tuple[str, str | None]:
        if not ds_ref:
            return "default", None
        if datasource_lookup is not None and ds_ref in datasource_lookup:
            return datasource_lookup[ds_ref]
        if datasource_lookup is not None and ds_ref.lower() in datasource_lookup:
            return datasource_lookup[ds_ref.lower()]
        return ds_ref, None

    raw_tables = data.get("tables")
    if isinstance(raw_tables, list):
        normalized_tables: list[dict[str, Any]] = []
        for raw_tbl in raw_tables:
            if not isinstance(raw_tbl, Mapping):
                normalized_tables.append(raw_tbl)
                continue
            tbl = dict(raw_tbl)
            ds_hint = str(tbl.pop("datasource", "") or tbl.get("datasource_id") or top_ds).strip()
            resolved_id, resolved_dialect = _resolve_ds(ds_hint)
            if ds_hint and datasource_lookup is not None and resolved_dialect is None:
                warnings.append(
                    f"数据源 '{ds_hint}' 未在已配置数据源中找到，"
                    f"已按原样写入 datasource_id='{resolved_id}'。"
                )
            tbl["datasource_id"] = resolved_id
            if not tbl.get("dialect"):
                if resolved_dialect is not None:
                    tbl["dialect"] = resolved_dialect
                else:
                    tbl["dialect"] = "mysql"
            tbl_domain = str(tbl.pop("domain", "") or top_domain).strip()
            if tbl_domain:
                raw_meta = tbl.get("metadata_json")
                if raw_meta is not None and not isinstance(raw_meta, Mapping):
                    raise RecoverableToolError(
                        "INVALID_SEMANTIC_BUNDLE",
                        "Field 'metadata_json' on table entry must be a mapping.",
                    )
                meta = dict(raw_meta or {})
                meta.setdefault("domain", tbl_domain)
                tbl["metadata_json"] = meta
            normalized_tables.append(tbl)
        data["tables"] = normalized_tables

    if top_domain:
        for list_key in ("metrics", "terms"):
            items = data.get(list_key)
            if isinstance(items, list):
                updated_items: list[Any] = []
                for item in items:
                    if isinstance(item, Mapping):
                        copied = dict(item)
                        if not copied.get("domain"):
                            copied["domain"] = top_domain
                        updated_items.append(copied)
                    else:
                        updated_items.append(item)
                data[list_key] = updated_items

    try:
        bundle = SemanticBundle.model_validate(data)
    except ValidationError as exc:
        raise RecoverableToolError(
            "INVALID_SEMANTIC_BUNDLE", f"Semantic bundle validation failed: {exc}"
        ) from exc
    return bundle, warnings
