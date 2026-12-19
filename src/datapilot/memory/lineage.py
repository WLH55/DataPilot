"""DataObject DAG lineage manager and deterministic partial invalidation planner."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import ColumnMeta, DataObjectMeta
from datapilot.db.tables import data_objects
from datapilot.memory.models import (
    InvalidationPlan,
    LineageRecord,
    LineageStatus,
    ensure_aware_datetime,
    strip_required,
)


def _target_stale_status(record: LineageRecord, ref_now: datetime) -> LineageStatus:
    if (
        ref_now >= ensure_aware_datetime(record.expires_at)
        or record.status is LineageStatus.EXPIRED
    ):
        return LineageStatus.EXPIRED
    return LineageStatus.STALE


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


def plan_invalidation(
    records: Sequence[LineageRecord],
    changed_obj_ids: Collection[str] = (),
    *,
    now: datetime | None = None,
    mark_cross_day_stale: bool = True,
) -> InvalidationPlan:
    """Compute reusable vs. stale DataObjects via cycle-safe downstream DAG propagation."""
    if not records:
        return InvalidationPlan()

    ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)
    record_by_id: dict[str, LineageRecord] = {rec.meta.obj_id: rec for rec in records}
    changed_set = {obj_id.strip() for obj_id in changed_obj_ids if obj_id.strip()}

    dependents: dict[str, list[str]] = defaultdict(list)
    for obj_id, rec in record_by_id.items():
        for upstream_id in rec.meta.upstream_ids:
            dependents[upstream_id].append(obj_id)

    reasons: dict[str, str] = {}
    for obj_id, rec in record_by_id.items():
        created_at = ensure_aware_datetime(rec.meta.created_at)
        expires_at = ensure_aware_datetime(rec.expires_at)
        if obj_id in changed_set:
            reasons[obj_id] = "modified"
        elif ref_now >= expires_at:
            reasons[obj_id] = (
                rec.stale_reason or "ttl_expired"
                if rec.status is LineageStatus.EXPIRED
                else "ttl_expired"
            )
        elif mark_cross_day_stale and created_at.astimezone(ref_now.tzinfo).date() < ref_now.date():
            reasons[obj_id] = "cross_day"
        elif rec.status is LineageStatus.EXPIRED:
            reasons[obj_id] = rec.stale_reason or "expired"
        elif rec.status is LineageStatus.STALE:
            reasons[obj_id] = rec.stale_reason or "stale"

    queue: deque[str] = deque(reasons)
    for changed_id in changed_obj_ids:
        cleaned = changed_id.strip()
        if cleaned and cleaned not in reasons:
            queue.append(cleaned)
    visited: set[str] = set(queue)

    while queue:
        src_id = queue.popleft()
        for child_id in dependents.get(src_id, ()):
            if child_id not in reasons:
                reasons[child_id] = f"upstream_stale:{src_id}"
            if child_id not in visited:
                visited.add(child_id)
                queue.append(child_id)

    stale_ids = tuple(obj_id for obj_id in record_by_id if obj_id in reasons)
    reusable_ids = tuple(obj_id for obj_id in record_by_id if obj_id not in reasons)
    ordered_reasons = {obj_id: reasons[obj_id] for obj_id in stale_ids}
    return InvalidationPlan(
        reusable_ids=reusable_ids,
        stale_ids=stale_ids,
        reasons=ordered_reasons,
    )


class LineageManager:
    """Tracks DataObject lineage in PostgreSQL (SQLAlchemy Core) or in-memory mode."""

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

    async def apply_invalidation(
        self,
        session_id: str,
        changed_obj_ids: Collection[str] = (),
        *,
        now: datetime | None = None,
        mark_cross_day_stale: bool = True,
    ) -> InvalidationPlan:
        """Evaluate invalidation plan for a session and persist stale/expired statuses."""
        clean_session = strip_required(session_id, "session_id")
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)

        if self._engine is None:
            records = await self.list_session_objects(clean_session)
            plan = plan_invalidation(
                records,
                changed_obj_ids,
                now=ref_now,
                mark_cross_day_stale=mark_cross_day_stale,
            )
            for obj_id in plan.stale_ids:
                rec = self._records[obj_id]
                new_status = _target_stale_status(rec, ref_now)
                new_reason = plan.reasons[obj_id]
                if rec.status is not new_status or rec.stale_reason != new_reason:
                    self._records[obj_id] = rec.model_copy(
                        update={"status": new_status, "stale_reason": new_reason}
                    )
            return plan

        async with self._engine.begin() as conn:
            stmt = (
                select(data_objects)
                .where(data_objects.c.session_id == clean_session)
                .order_by(data_objects.c.created_at.asc(), data_objects.c.obj_id.asc())
            )
            rows = (await conn.execute(stmt)).mappings().all()
            records = [_row_to_lineage_record(row) for row in rows]
            plan = plan_invalidation(
                records,
                changed_obj_ids,
                now=ref_now,
                mark_cross_day_stale=mark_cross_day_stale,
            )
            by_id = {rec.meta.obj_id: rec for rec in records}
            for obj_id in plan.stale_ids:
                rec = by_id[obj_id]
                new_status = _target_stale_status(rec, ref_now)
                new_reason = plan.reasons[obj_id]
                if rec.status is not new_status or rec.stale_reason != new_reason:
                    await conn.execute(
                        update(data_objects)
                        .where(data_objects.c.obj_id == obj_id)
                        .values(status=new_status.value, stale_reason=new_reason)
                    )
        return plan

    async def purge_expired(self, *, now: datetime | None = None) -> int:
        """Delete expired lineage records and return the number of purged rows."""
        ref_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)
        if self._engine is None:
            expired_ids = [
                obj_id
                for obj_id, rec in self._records.items()
                if ensure_aware_datetime(rec.expires_at) <= ref_now
                or rec.status is LineageStatus.EXPIRED
            ]
            for obj_id in expired_ids:
                del self._records[obj_id]
            return len(expired_ids)

        stmt = delete(data_objects).where(
            or_(
                data_objects.c.expires_at <= ref_now,
                data_objects.c.status == LineageStatus.EXPIRED.value,
            )
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0)
