"""Minimal DataObject lineage manager for recording and retrieving session objects."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import ColumnMeta, DataObjectMeta
from datapilot.db.tables import data_objects
from datapilot.memory.models import (
    LineageRecord,
    LineageStatus,
    ensure_aware_datetime,
    strip_required,
)


def _row_to_lineage_record(row: Mapping[Any, Any]) -> LineageRecord:
    columns = tuple(ColumnMeta.model_validate(item) for item in (row["columns_json"] or ()))
    meta = DataObjectMeta(
        obj_id=str(row["obj_id"]),
        source_kind=row["source_kind"],
        upstream_ids=tuple(str(uid) for uid in (row["upstream_ids"] or ())),
        filter_signature=str(row["filter_signature"] or ""),
        parquet_uri=str(row["parquet_uri"]),
        columns=columns,
        row_count=int(row["row_count"]),
        created_at=row["created_at"],
    )
    return LineageRecord(
        meta=meta,
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"] or ""),
        status=LineageStatus(row["status"]),
        stale_reason=row["stale_reason"],
        expires_at=row["expires_at"],
    )


class LineageManager:
    """Tracks DataObject metadata in PostgreSQL (SQLAlchemy Core) or in-memory mode."""

    def __init__(self, engine: AsyncEngine | None = None, *, default_ttl_hours: int = 24) -> None:
        if default_ttl_hours <= 0:
            raise ValueError("default_ttl_hours must be positive.")
        self._engine = engine
        self._default_ttl_hours = default_ttl_hours
        self._records: dict[str, LineageRecord] = {}

    async def record_object(
        self,
        meta: DataObjectMeta,
        *,
        session_id: str,
        user_id: str = "",
        ttl_hours: int | None = None,
    ) -> LineageRecord:
        """Persist a DataObjectMeta lineage node with computed TTL expiration."""
        effective_ttl = self._default_ttl_hours if ttl_hours is None else ttl_hours
        if effective_ttl <= 0:
            raise ValueError("ttl_hours must be positive.")

        created_at = ensure_aware_datetime(meta.created_at)
        expires_at = created_at + timedelta(hours=effective_ttl)
        record = LineageRecord(
            meta=meta,
            session_id=session_id,
            user_id=user_id,
            status=LineageStatus.ACTIVE,
            stale_reason=None,
            expires_at=expires_at,
        )
        if self._engine is None:
            self._records[meta.obj_id] = record
            return record

        values: dict[str, Any] = {
            "obj_id": meta.obj_id,
            "session_id": record.session_id,
            "user_id": record.user_id,
            "source_kind": meta.source_kind,
            "upstream_ids": list(meta.upstream_ids),
            "filter_signature": meta.filter_signature,
            "parquet_uri": meta.parquet_uri,
            "columns_json": [col.model_dump(mode="json") for col in meta.columns],
            "row_count": meta.row_count,
            "status": record.status.value,
            "stale_reason": record.stale_reason,
            "created_at": created_at,
            "expires_at": expires_at,
        }
        update_values = {k: v for k, v in values.items() if k != "obj_id"}
        stmt = (
            pg_insert(data_objects)
            .values(**values)
            .on_conflict_do_update(index_elements=[data_objects.c.obj_id], set_=update_values)
            .returning(data_objects)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_lineage_record(row)

    async def get_object(self, session_id: str, obj_id: str) -> LineageRecord | None:
        """Fetch a single DataObject lineage record scoped to its owning session."""
        clean_session = strip_required(session_id, "session_id")
        clean_obj = strip_required(obj_id, "obj_id")
        if self._engine is None:
            rec = self._records.get(clean_obj)
            if rec is None or rec.session_id != clean_session:
                return None
            return rec

        stmt = select(data_objects).where(
            and_(
                data_objects.c.session_id == clean_session,
                data_objects.c.obj_id == clean_obj,
            )
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_lineage_record(row) if row is not None else None

    async def list_session_objects(self, session_id: str) -> list[LineageRecord]:
        """List all DataObject lineage records belonging to a session in deterministic order."""
        clean_session = strip_required(session_id, "session_id")
        if self._engine is None:
            matched = [rec for rec in self._records.values() if rec.session_id == clean_session]
            return sorted(
                matched,
                key=lambda rec: (ensure_aware_datetime(rec.meta.created_at), rec.meta.obj_id),
            )

        stmt = (
            select(data_objects)
            .where(data_objects.c.session_id == clean_session)
            .order_by(data_objects.c.created_at.asc(), data_objects.c.obj_id.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_lineage_record(row) for row in rows]
