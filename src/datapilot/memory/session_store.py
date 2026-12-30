"""PostgreSQL 3-table SessionStore implementation using SQLAlchemy 2.0 Core."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import delete, desc, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import (
    Additivity,
    ChatMessage,
    ChatRole,
    ChatToolCall,
    ColumnDisplayMeta,
    ColumnSemanticRole,
    ColumnSourceKind,
    ColumnValueType,
    DataObjectMeta,
    DataObjectSourceKind,
    GuardrailLane,
    SessionDetail,
    SessionState,
    SessionStatus,
    SessionTurnRecord,
)
from datapilot.core.errors import ConflictError, ForbiddenError, NotFoundError
from datapilot.db.tables import agent_data_objects, agent_sessions, agent_turns
from datapilot.semantic.retriever import compute_access_scope_hash

__all__ = ["PgSessionStore", "compute_access_scope_hash"]


def _serialize_message(msg: ChatMessage) -> dict[str, Any]:
    out: dict[str, Any] = {
        "role": msg.role,
        "content": msg.content,
    }
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments,
                **({"extra_content": dict(tc.extra_content)} if tc.extra_content else {}),
            }
            for tc in msg.tool_calls
        ]
    if msg.tool_call_id is not None:
        out["tool_call_id"] = msg.tool_call_id
    if msg.name is not None:
        out["name"] = msg.name
    if msg.reasoning_content is not None:
        out["reasoning_content"] = msg.reasoning_content
    if msg.extra_content is not None:
        out["extra_content"] = dict(msg.extra_content)
    return out


def _deserialize_message(raw: Mapping[str, Any]) -> ChatMessage:
    raw_tcs = raw.get("tool_calls") or ()
    tcs = tuple(
        ChatToolCall(
            id=str(tc["id"]),
            name=str(tc["name"]),
            arguments=str(tc.get("arguments", "{}")),
            extra_content=dict(tc["extra_content"])
            if isinstance(tc.get("extra_content"), Mapping)
            else None,
        )
        for tc in raw_tcs
    )
    extra = raw.get("extra_content")
    return ChatMessage(
        role=cast(ChatRole, str(raw["role"])),
        content=None if raw.get("content") is None else str(raw["content"]),
        tool_calls=tcs,
        tool_call_id=None if raw.get("tool_call_id") is None else str(raw["tool_call_id"]),
        name=None if raw.get("name") is None else str(raw["name"]),
        reasoning_content=(
            None if raw.get("reasoning_content") is None else str(raw["reasoning_content"])
        ),
        extra_content=dict(extra) if isinstance(extra, Mapping) else None,
    )


def _serialize_column_meta(col: ColumnDisplayMeta) -> dict[str, Any]:
    return {
        "key": col.key,
        "display_name": col.display_name,
        "source_kind": col.source_kind,
        "lane": col.lane,
        "unit": col.unit,
        "metric_code": col.metric_code,
        "table_ref": col.table_ref,
        "column_name": col.column_name,
        "is_masked": col.is_masked,
        "has_value_anchors": col.has_value_anchors,
        "additivity": col.additivity,
        "value_type": col.value_type,
        "semantic_role": col.semantic_role,
    }


def _deserialize_column_meta(raw: Mapping[str, Any]) -> ColumnDisplayMeta:
    return ColumnDisplayMeta(
        key=str(raw["key"]),
        display_name=str(raw["display_name"]),
        source_kind=cast(ColumnSourceKind, str(raw.get("source_kind", "column"))),
        lane=cast(GuardrailLane, str(raw.get("lane", "green"))),
        unit=None if raw.get("unit") is None else str(raw["unit"]),
        metric_code=None if raw.get("metric_code") is None else str(raw["metric_code"]),
        table_ref=None if raw.get("table_ref") is None else str(raw["table_ref"]),
        column_name=None if raw.get("column_name") is None else str(raw["column_name"]),
        is_masked=bool(raw.get("is_masked", False)),
        has_value_anchors=bool(raw.get("has_value_anchors", False)),
        additivity=(
            None if raw.get("additivity") is None else cast(Additivity, str(raw["additivity"]))
        ),
        value_type=(
            None if raw.get("value_type") is None else cast(ColumnValueType, str(raw["value_type"]))
        ),
        semantic_role=(
            None
            if raw.get("semantic_role") is None
            else cast(ColumnSemanticRole, str(raw["semantic_role"]))
        ),
    )


def _truncate_title(text: str, max_len: int = 60) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "新对话"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _extract_frozen_at(
    frozen_objects: Mapping[str, Any] | None,
    fallback_dt: datetime | None,
) -> str | None:
    if isinstance(frozen_objects, Mapping):
        for snap in frozen_objects.values():
            if isinstance(snap, Mapping):
                val = snap.get("frozen_at")
                if isinstance(val, str) and val.strip():
                    return val
    return fallback_dt.isoformat() if fallback_dt is not None else None


def _row_to_data_object_meta(row: Mapping[Any, Any]) -> DataObjectMeta:
    raw_cols = row.get("columns_meta") or ()
    cols = tuple(_deserialize_column_meta(c) for c in raw_cols if isinstance(c, Mapping))
    raw_wm = row.get("watermark_snapshot") or {}
    wm = {str(k): str(v) for k, v in raw_wm.items()} if isinstance(raw_wm, Mapping) else {}
    return DataObjectMeta(
        obj_id=str(row["obj_id"]),
        sql=str(row["sql"]),
        columns=cols,
        row_count=int(row["row_count"]),
        lane=cast(GuardrailLane, str(row.get("lane", "green"))),
        yellow_reasons=tuple(str(x) for x in (row.get("yellow_reasons") or ())),
        parquet_uri=None if row.get("parquet_uri") is None else str(row["parquet_uri"]),
        parent_obj_ids=tuple(str(x) for x in (row.get("parent_obj_ids") or ())),
        referenced_tables=tuple(str(x) for x in (row.get("referenced_tables") or ())),
        domain_code=None if row.get("domain_code") is None else str(row["domain_code"]),
        source_kind=cast(DataObjectSourceKind, str(row.get("source_kind", "warehouse"))),
        is_truncated=bool(row.get("is_truncated", False)),
        datasource_code=(
            None if row.get("datasource_code") is None else str(row["datasource_code"])
        ),
        watermark_snapshot=wm,
        access_scope_hash=(
            None if row.get("access_scope_hash") is None else str(row["access_scope_hash"])
        ),
        created_at=row.get("created_at"),
        expires_at=row.get("expires_at"),
        invalidated_at=row.get("invalidated_at"),
    )


def _obj_seq_key(obj: DataObjectMeta) -> tuple[int, str]:
    suffix = obj.obj_id.removeprefix("obj_")
    return (int(suffix) if suffix.isdigit() else 0, obj.obj_id)


class PgSessionStore:
    """PostgreSQL 3-table SessionStore with optimistic locking and lossless turn history."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def load(self, session_id: str) -> SessionState | None:
        """Load session working state, turn count, and DataObject manifest."""
        async with self._engine.connect() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(agent_sessions).where(agent_sessions.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
            if sess_row is None:
                return None

            turn_count = int(
                (
                    await conn.execute(
                        select(func.count())
                        .select_from(agent_turns)
                        .where(agent_turns.c.session_id == session_id)
                    )
                ).scalar_one()
            )
            obj_rows = (
                (
                    await conn.execute(
                        select(agent_data_objects)
                        .where(agent_data_objects.c.session_id == session_id)
                        .order_by(agent_data_objects.c.created_at, agent_data_objects.c.obj_id)
                    )
                )
                .mappings()
                .all()
            )

        messages = [
            _deserialize_message(m)
            for m in (sess_row["working_messages"] or ())
            if isinstance(m, Mapping)
        ]
        objects = sorted((_row_to_data_object_meta(r) for r in obj_rows), key=_obj_seq_key)
        visible_refs = [str(ref) for ref in (sess_row["visible_table_refs"] or ())]

        return SessionState(
            session_id=str(sess_row["session_id"]),
            messages=messages,
            data_objects=objects,
            status=cast(SessionStatus, str(sess_row["status"])),
            pending_tool_call_id=None,
            actor=str(sess_row["actor"]),
            domain_code=(None if sess_row["domain_code"] is None else str(sess_row["domain_code"])),
            version=int(sess_row["version"]),
            access_scope_hash=(
                None
                if sess_row["access_scope_hash"] is None
                else str(sess_row["access_scope_hash"])
            ),
            visible_table_refs=visible_refs,
            compression_summary=(
                None
                if sess_row["compression_summary"] is None
                else str(sess_row["compression_summary"])
            ),
            turn_count=turn_count,
            pending_turn=None,
        )

    async def save(self, state: SessionState) -> None:
        """Atomically persist session state, optimistic version bump, new turn, and objects."""
        serialized_msgs = [_serialize_message(m) for m in state.messages]
        visible_refs = sorted(set(state.visible_table_refs))
        now = datetime.now(UTC)

        async with self._engine.begin() as conn:
            if state.version == 0:
                try:
                    await conn.execute(
                        agent_sessions.insert().values(
                            session_id=state.session_id,
                            actor=state.actor,
                            domain_code=state.domain_code,
                            status=state.status,
                            version=1,
                            access_scope_hash=state.access_scope_hash,
                            visible_table_refs=visible_refs,
                            working_messages=serialized_msgs,
                            compression_summary=state.compression_summary,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                except IntegrityError as exc:
                    raise ConflictError(
                        f"会话 '{state.session_id}' 发生并发创建冲突，请稍后重试"
                    ) from exc
                new_version = 1
            else:
                res = await conn.execute(
                    update(agent_sessions)
                    .where(
                        agent_sessions.c.session_id == state.session_id,
                        agent_sessions.c.version == state.version,
                    )
                    .values(
                        domain_code=state.domain_code,
                        status=state.status,
                        version=state.version + 1,
                        access_scope_hash=state.access_scope_hash,
                        visible_table_refs=visible_refs,
                        working_messages=serialized_msgs,
                        compression_summary=state.compression_summary,
                        updated_at=now,
                    )
                )
                if res.rowcount != 1:
                    raise ConflictError(
                        f"会话 '{state.session_id}' 存在并发写入冲突（版本过期），请刷新后重试"
                    )
                new_version = state.version + 1

            turn_index_for_objs = state.turn_count or 1
            if state.pending_turn is not None:
                pt = state.pending_turn
                turn_index_for_objs = pt.turn_index
                await conn.execute(
                    agent_turns.insert().values(
                        session_id=state.session_id,
                        turn_index=pt.turn_index,
                        user_question=pt.user_question,
                        assistant_answer=pt.assistant_answer,
                        grounding_severity=pt.grounding_severity,
                        produced_obj_ids=list(pt.produced_obj_ids),
                        tool_trace=[dict(item) for item in pt.tool_trace],
                        token_usage={str(k): int(v) for k, v in pt.token_usage.items()},
                        report_blocks=[dict(b) for b in pt.report_blocks],
                        frozen_objects={str(k): dict(v) for k, v in pt.frozen_objects.items()},
                        created_at=pt.created_at or now,
                    )
                )

            for obj in state.data_objects:
                stmt = pg_insert(agent_data_objects).values(
                    session_id=state.session_id,
                    obj_id=obj.obj_id,
                    turn_index=turn_index_for_objs,
                    source_kind=obj.source_kind,
                    domain_code=obj.domain_code,
                    datasource_code=obj.datasource_code,
                    sql=obj.sql,
                    columns_meta=[_serialize_column_meta(c) for c in obj.columns],
                    row_count=obj.row_count,
                    is_truncated=obj.is_truncated,
                    lane=obj.lane,
                    yellow_reasons=list(obj.yellow_reasons),
                    parquet_uri=obj.parquet_uri,
                    parent_obj_ids=list(obj.parent_obj_ids),
                    referenced_tables=list(obj.referenced_tables),
                    watermark_snapshot=dict(obj.watermark_snapshot),
                    access_scope_hash=obj.access_scope_hash,
                    expires_at=obj.expires_at,
                    invalidated_at=obj.invalidated_at,
                    created_at=obj.created_at or now,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["session_id", "obj_id"],
                    set_={
                        "invalidated_at": stmt.excluded.invalidated_at,
                        "expires_at": stmt.excluded.expires_at,
                    },
                )
                await conn.execute(stmt)

        state.version = new_version
        if state.pending_turn is not None:
            state.turn_count = max(state.turn_count, state.pending_turn.turn_index)
            state.pending_turn = None

    async def get_session_detail(self, session_id: str, *, actor: str) -> SessionDetail:
        """Load full read-only session detail (enforcing actor ownership)."""
        async with self._engine.connect() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(agent_sessions).where(agent_sessions.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
            if sess_row is None:
                raise NotFoundError(f"会话 '{session_id}' 不存在")
            if str(sess_row["actor"]) != actor:
                raise ForbiddenError("无权查看其他用户的会话记录")

            turn_rows = (
                (
                    await conn.execute(
                        select(agent_turns)
                        .where(agent_turns.c.session_id == session_id)
                        .order_by(agent_turns.c.turn_index)
                    )
                )
                .mappings()
                .all()
            )
            obj_rows = (
                (
                    await conn.execute(
                        select(agent_data_objects)
                        .where(agent_data_objects.c.session_id == session_id)
                        .order_by(agent_data_objects.c.created_at, agent_data_objects.c.obj_id)
                    )
                )
                .mappings()
                .all()
            )

        turns = tuple(
            SessionTurnRecord(
                turn_index=int(r["turn_index"]),
                user_question=str(r["user_question"]),
                assistant_answer=str(r["assistant_answer"]),
                grounding_severity=str(r["grounding_severity"]),
                produced_obj_ids=tuple(str(x) for x in (r["produced_obj_ids"] or ())),
                tool_trace=tuple(
                    dict(item) for item in (r["tool_trace"] or ()) if isinstance(item, Mapping)
                ),
                token_usage=(
                    {str(k): int(v) for k, v in r["token_usage"].items()}
                    if isinstance(r["token_usage"], Mapping)
                    else {}
                ),
                created_at=r["created_at"],
                report_blocks=tuple(
                    dict(item)
                    for item in (r.get("report_blocks") or ())
                    if isinstance(item, Mapping)
                ),
                frozen_objects=(
                    {
                        str(k): dict(v)
                        for k, v in r["frozen_objects"].items()
                        if isinstance(v, Mapping)
                    }
                    if isinstance(r.get("frozen_objects"), Mapping)
                    else {}
                ),
            )
            for r in turn_rows
        )
        objects = tuple(sorted((_row_to_data_object_meta(r) for r in obj_rows), key=_obj_seq_key))

        return SessionDetail(
            session_id=str(sess_row["session_id"]),
            actor=str(sess_row["actor"]),
            domain_code=(None if sess_row["domain_code"] is None else str(sess_row["domain_code"])),
            status=cast(SessionStatus, str(sess_row["status"])),
            version=int(sess_row["version"]),
            access_scope_hash=(
                None
                if sess_row["access_scope_hash"] is None
                else str(sess_row["access_scope_hash"])
            ),
            visible_table_refs=tuple(str(x) for x in (sess_row["visible_table_refs"] or ())),
            compression_summary=(
                None
                if sess_row["compression_summary"] is None
                else str(sess_row["compression_summary"])
            ),
            created_at=sess_row["created_at"],
            updated_at=sess_row["updated_at"],
            turns=turns,
            data_objects=objects,
        )

    async def list_sessions(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List actor-owned sessions ordered by updated_at DESC with turn/report summaries."""
        async with self._engine.connect() as conn:
            total = int(
                (
                    await conn.execute(
                        select(func.count())
                        .select_from(agent_sessions)
                        .where(agent_sessions.c.actor == actor)
                    )
                ).scalar_one()
            )
            if total == 0:
                return [], 0

            sess_rows = (
                (
                    await conn.execute(
                        select(
                            agent_sessions.c.session_id,
                            agent_sessions.c.domain_code,
                            agent_sessions.c.created_at,
                            agent_sessions.c.updated_at,
                        )
                        .where(agent_sessions.c.actor == actor)
                        .order_by(
                            desc(agent_sessions.c.updated_at),
                            desc(agent_sessions.c.session_id),
                        )
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .mappings()
                .all()
            )
            if not sess_rows:
                return [], total

            sids = [str(r["session_id"]) for r in sess_rows]
            agg_rows = (
                (
                    await conn.execute(
                        select(
                            agent_turns.c.session_id,
                            func.count().label("turn_count"),
                            func.bool_or(
                                func.jsonb_array_length(agent_turns.c.report_blocks) > 0
                            ).label("has_reports"),
                        )
                        .where(agent_turns.c.session_id.in_(sids))
                        .group_by(agent_turns.c.session_id)
                    )
                )
                .mappings()
                .all()
            )
            agg_by_sid = {
                str(r["session_id"]): (int(r["turn_count"]), bool(r["has_reports"]))
                for r in agg_rows
            }
            first_turn_rows = (
                (
                    await conn.execute(
                        select(agent_turns.c.session_id, agent_turns.c.user_question)
                        .distinct(agent_turns.c.session_id)
                        .where(agent_turns.c.session_id.in_(sids))
                        .order_by(agent_turns.c.session_id, agent_turns.c.turn_index)
                    )
                )
                .mappings()
                .all()
            )
            title_by_sid = {
                str(r["session_id"]): _truncate_title(str(r["user_question"]))
                for r in first_turn_rows
            }

        items: list[dict[str, Any]] = []
        for r in sess_rows:
            sid = str(r["session_id"])
            turn_count, has_reports = agg_by_sid.get(sid, (0, False))
            items.append(
                {
                    "session_id": sid,
                    "title": title_by_sid.get(sid, "新对话"),
                    "domain_code": None if r["domain_code"] is None else str(r["domain_code"]),
                    "turn_count": turn_count,
                    "has_reports": has_reports,
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                }
            )
        return items, total

    async def delete_session(self, session_id: str, *, actor: str) -> None:
        """Delete one actor-owned session (cascading turns and data objects)."""
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        select(agent_sessions.c.actor).where(
                            agent_sessions.c.session_id == session_id
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFoundError(f"会话 '{session_id}' 不存在")
            if str(row["actor"]) != actor:
                raise ForbiddenError("无权删除其他用户的会话记录")
            await conn.execute(
                delete(agent_sessions).where(agent_sessions.c.session_id == session_id)
            )

    async def list_reports(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List actor-owned turns with non-empty report_blocks ordered by created_at DESC."""
        report_filter = (
            agent_sessions.c.actor == actor,
            func.jsonb_array_length(agent_turns.c.report_blocks) > 0,
        )
        joined = agent_turns.join(
            agent_sessions,
            agent_turns.c.session_id == agent_sessions.c.session_id,
        )
        async with self._engine.connect() as conn:
            total = int(
                (
                    await conn.execute(
                        select(func.count()).select_from(joined).where(*report_filter)
                    )
                ).scalar_one()
            )
            if total == 0:
                return [], 0
            rows = (
                (
                    await conn.execute(
                        select(
                            agent_turns.c.id,
                            agent_turns.c.session_id,
                            agent_turns.c.turn_index,
                            agent_turns.c.user_question,
                            agent_turns.c.report_blocks,
                            agent_turns.c.frozen_objects,
                            agent_turns.c.created_at,
                        )
                        .select_from(joined)
                        .where(*report_filter)
                        .order_by(desc(agent_turns.c.created_at), desc(agent_turns.c.id))
                        .limit(limit)
                        .offset(offset)
                    )
                )
                .mappings()
                .all()
            )

        items: list[dict[str, Any]] = []
        for r in rows:
            blocks = [b for b in (r["report_blocks"] or ()) if isinstance(b, Mapping)]
            first_title = blocks[0].get("title") if blocks else None
            title = (
                str(first_title).strip()
                if isinstance(first_title, str) and first_title.strip()
                else _truncate_title(str(r["user_question"]))
            )
            created_dt = r["created_at"]
            items.append(
                {
                    "turn_id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "turn_index": int(r["turn_index"]),
                    "title": title,
                    "block_count": len(blocks),
                    "block_kinds": [str(b.get("kind", "")) for b in blocks],
                    "frozen_at": _extract_frozen_at(r["frozen_objects"], created_dt),
                    "created_at": created_dt.isoformat() if created_dt else None,
                }
            )
        return items, total

    async def load_frozen_object(
        self,
        session_id: str,
        obj_id: str,
        *,
        actor: str,
    ) -> dict[str, Any] | None:
        """Load the latest frozen snapshot of obj_id within an actor-owned session."""
        async with self._engine.connect() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(agent_sessions.c.actor).where(
                            agent_sessions.c.session_id == session_id
                        )
                    )
                )
                .mappings()
                .first()
            )
            if sess_row is None:
                raise NotFoundError(f"会话 '{session_id}' 不存在")
            if str(sess_row["actor"]) != actor:
                raise ForbiddenError("无权查看其他用户的会话记录")

            turn_row = (
                (
                    await conn.execute(
                        select(agent_turns.c.frozen_objects)
                        .where(
                            agent_turns.c.session_id == session_id,
                            func.jsonb_exists(agent_turns.c.frozen_objects, obj_id),
                        )
                        .order_by(desc(agent_turns.c.turn_index))
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
        if turn_row is None:
            return None
        frozen_map = turn_row["frozen_objects"]
        if isinstance(frozen_map, Mapping) and isinstance(frozen_map.get(obj_id), Mapping):
            return dict(frozen_map[obj_id])
        return None

    async def mark_objects_invalidated(
        self,
        session_id: str,
        obj_ids: Sequence[str],
        *,
        invalidated_at: datetime | None = None,
    ) -> int:
        """Mark the given session objects invalidated in PostgreSQL."""
        if not obj_ids:
            return 0
        ts = invalidated_at if invalidated_at is not None else datetime.now(UTC)
        async with self._engine.begin() as conn:
            res = await conn.execute(
                update(agent_data_objects)
                .where(
                    agent_data_objects.c.session_id == session_id,
                    agent_data_objects.c.obj_id.in_(list(obj_ids)),
                    agent_data_objects.c.invalidated_at.is_(None),
                )
                .values(invalidated_at=ts)
            )
            return int(res.rowcount or 0)

    async def list_expired_objects(
        self,
        *,
        now_utc: datetime | None = None,
        limit: int = 1000,
    ) -> list[tuple[str, str]]:
        """List active (session_id, obj_id) pairs whose expires_at has passed."""
        now = now_utc if now_utc is not None else datetime.now(UTC)
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(agent_data_objects.c.session_id, agent_data_objects.c.obj_id)
                    .where(
                        agent_data_objects.c.invalidated_at.is_(None),
                        agent_data_objects.c.expires_at.is_not(None),
                        agent_data_objects.c.expires_at <= now,
                    )
                    .limit(limit)
                )
            ).all()
        return [(str(r[0]), str(r[1])) for r in rows]
