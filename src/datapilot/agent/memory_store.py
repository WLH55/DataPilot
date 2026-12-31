"""Zero-dependency in-memory SessionStore for tests, evals, and offline Agent runs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from datapilot.core.contracts import (
    SessionDetail,
    SessionState,
    SessionTurnRecord,
    extract_frozen_at,
    truncate_session_title,
)
from datapilot.core.errors import ConflictError, ForbiddenError, NotFoundError

__all__ = ["InMemorySessionStore"]


class InMemorySessionStore:
    """In-memory SessionStore supporting optimistic locking and lossless turns."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._turns: dict[str, list[tuple[int, SessionTurnRecord]]] = {}
        self._timestamps: dict[str, tuple[datetime, datetime]] = {}
        self._next_turn_id = 1

    async def load(self, session_id: str) -> SessionState | None:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        return SessionState(
            session_id=state.session_id,
            messages=list(state.messages),
            data_objects=list(state.data_objects),
            status=state.status,
            pending_ask=state.pending_ask,
            actor=state.actor,
            domain_code=state.domain_code,
            version=state.version,
            access_scope_hash=state.access_scope_hash,
            visible_table_refs=list(state.visible_table_refs),
            compression_summary=state.compression_summary,
            turn_count=state.turn_count,
            pending_turn=None,
        )

    async def save(self, state: SessionState) -> None:
        existing = self._sessions.get(state.session_id)
        now = datetime.now(UTC)
        if state.version == 0:
            if existing is not None:
                raise ConflictError(f"会话 '{state.session_id}' 发生并发创建冲突，请稍后重试")
            new_version = 1
            created_at = now
        else:
            if existing is None or existing.version != state.version:
                raise ConflictError(
                    f"会话 '{state.session_id}' 存在并发写入冲突（版本过期），请刷新后重试"
                )
            new_version = state.version + 1
            created_at = self._timestamps[state.session_id][0]

        turns = self._turns.setdefault(state.session_id, [])
        if state.pending_turn is not None:
            turns.append((self._next_turn_id, state.pending_turn))
            self._next_turn_id += 1
            state.turn_count = max(state.turn_count, state.pending_turn.turn_index)
            state.pending_turn = None

        state.version = new_version
        self._timestamps[state.session_id] = (created_at, now)
        self._sessions[state.session_id] = SessionState(
            session_id=state.session_id,
            messages=list(state.messages),
            data_objects=list(state.data_objects),
            status=state.status,
            pending_ask=state.pending_ask,
            actor=state.actor,
            domain_code=state.domain_code,
            version=new_version,
            access_scope_hash=state.access_scope_hash,
            visible_table_refs=list(state.visible_table_refs),
            compression_summary=state.compression_summary,
            turn_count=state.turn_count,
            pending_turn=None,
        )

    async def get_session_detail(self, session_id: str, *, actor: str) -> SessionDetail:
        state = self._sessions.get(session_id)
        if state is None:
            raise NotFoundError(f"会话 '{session_id}' 不存在")
        if state.actor != actor:
            raise ForbiddenError("无权查看其他用户的会话记录")
        created_at, updated_at = self._timestamps[session_id]
        return SessionDetail(
            session_id=state.session_id,
            actor=state.actor,
            domain_code=state.domain_code,
            status=state.status,
            version=state.version,
            access_scope_hash=state.access_scope_hash,
            visible_table_refs=tuple(state.visible_table_refs),
            compression_summary=state.compression_summary,
            created_at=created_at,
            updated_at=updated_at,
            turns=tuple(rec for _tid, rec in self._turns.get(session_id, ())),
            data_objects=tuple(state.data_objects),
            pending_ask=state.pending_ask,
        )

    async def list_sessions(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        owned = [
            (sid, st, self._timestamps[sid])
            for sid, st in self._sessions.items()
            if st.actor == actor
        ]
        owned.sort(key=lambda item: (item[2][1], item[0]), reverse=True)
        total = len(owned)
        items: list[dict[str, Any]] = []
        for sid, st, (created_at, updated_at) in owned[offset : offset + limit]:
            turn_records = [rec for _tid, rec in self._turns.get(sid, ())]
            if turn_records:
                title = truncate_session_title(turn_records[0].user_question)
            elif st.pending_ask is not None:
                title = truncate_session_title(st.pending_ask.turn_question)
            else:
                title = "新对话"
            items.append(
                {
                    "session_id": sid,
                    "title": title,
                    "domain_code": st.domain_code,
                    "turn_count": len(turn_records),
                    "has_reports": any(bool(t.report_blocks) for t in turn_records),
                    "status": st.status,
                    "created_at": created_at.isoformat(),
                    "updated_at": updated_at.isoformat(),
                }
            )
        return items, total

    async def delete_session(self, session_id: str, *, actor: str) -> None:
        state = self._sessions.get(session_id)
        if state is None:
            raise NotFoundError(f"会话 '{session_id}' 不存在")
        if state.actor != actor:
            raise ForbiddenError("无权删除其他用户的会话记录")
        self._sessions.pop(session_id, None)
        self._turns.pop(session_id, None)
        self._timestamps.pop(session_id, None)

    async def list_reports(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        entries: list[tuple[datetime, int, dict[str, Any]]] = []
        for sid, st in self._sessions.items():
            if st.actor != actor:
                continue
            for turn_id, rec in self._turns.get(sid, ()):
                if not rec.report_blocks:
                    continue
                first_title = rec.report_blocks[0].get("title")
                title = (
                    str(first_title).strip()
                    if isinstance(first_title, str) and first_title.strip()
                    else truncate_session_title(rec.user_question)
                )
                created_dt = rec.created_at or self._timestamps[sid][1]
                entries.append(
                    (
                        created_dt,
                        turn_id,
                        {
                            "turn_id": turn_id,
                            "session_id": sid,
                            "turn_index": rec.turn_index,
                            "title": title,
                            "block_count": len(rec.report_blocks),
                            "block_kinds": [str(b.get("kind", "")) for b in rec.report_blocks],
                            "frozen_at": extract_frozen_at(rec.frozen_objects, created_dt),
                            "created_at": created_dt.isoformat(),
                        },
                    )
                )
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        total = len(entries)
        return [entry[2] for entry in entries[offset : offset + limit]], total

    async def load_frozen_object(
        self,
        session_id: str,
        obj_id: str,
        *,
        actor: str,
    ) -> dict[str, Any] | None:
        state = self._sessions.get(session_id)
        if state is None:
            raise NotFoundError(f"会话 '{session_id}' 不存在")
        if state.actor != actor:
            raise ForbiddenError("无权查看其他用户的会话记录")
        for _tid, rec in reversed(self._turns.get(session_id, ())):
            if obj_id in rec.frozen_objects:
                return dict(rec.frozen_objects[obj_id])
        return None
