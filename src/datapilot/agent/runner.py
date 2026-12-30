"""Business-agnostic async Agent orchestration loop, reconciliation, and memory SessionStore."""

from __future__ import annotations

import inspect
import json
import math
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from datapilot.agent.budget import (
    LEVEL2_COMPRESS_RATIO,
    MAX_TOOL_PREVIEW_ROWS,
    build_turn_context_message,
    current_prompt_tokens,
    effective_context_limit,
    maybe_compress_context_level2,
    prune_old_tool_outputs,
    truncate_tool_payload,
)
from datapilot.agent.grounding import (
    GroundingSeverity,
    MaterializedDataObject,
    render_deterministic_fallback,
    render_soft_grounding_appendix,
    verify_answer_numbers,
)
from datapilot.agent.policy import (
    BrakeDecision,
    BrakeReason,
    FastPolicy,
    LoopCounters,
    canonical_tool_signature,
    check_hard_brakes,
)
from datapilot.agent.prompts import build_system_prompt
from datapilot.agent.tools import (
    RENDER_REPORT_BLOCK_TOOL_DEFINITION,
    TOOL_DEFINITIONS,
    AgentPorts,
    AgentToolExecutor,
    ToolArgumentError,
)
from datapilot.core.contracts import (
    AgentEvent,
    ChatMessage,
    ChatToolCall,
    ColumnDisplayMeta,
    DataObjectMeta,
    SessionDetail,
    SessionState,
    SessionStore,
    SessionTurnRecord,
    check_object_invalidation_reason,
)
from datapilot.core.errors import ConflictError, ForbiddenError, NotFoundError
from datapilot.core.visualization import TableReportBlock
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.data.guardrails.translator import format_cell_display
from datapilot.llm.chat import ModelRouter
from datapilot.semantic.retriever import AccessScope, compute_access_scope_hash

DEFAULT_TIMEZONE = ZoneInfo("Asia/Shanghai")
INTERRUPTED_TOOL_PAYLOAD = json.dumps(
    {
        "status": "interrupted",
        "message": "上次执行因服务中断未完成，未产出数据，请按需重试",
    },
    ensure_ascii=False,
)

__all__ = [
    "AgentRunResult",
    "AgentRunner",
    "DEFAULT_TIMEZONE",
    "INTERRUPTED_TOOL_PAYLOAD",
    "InMemorySessionStore",
    "reconcile_dangling_tool_calls",
]


def reconcile_dangling_tool_calls(messages: Sequence[ChatMessage]) -> list[ChatMessage]:
    """Ensure every historical assistant tool_call_id has a matching role='tool' receipt.

    Missing receipts receive a synthetic status='interrupted' tool message right after any
    existing sibling tool results, preserving completed sibling outcomes and preventing HTTP 400.
    """
    reconciled: list[ChatMessage] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        reconciled.append(msg)
        idx += 1
        if msg.role != "assistant" or not msg.tool_calls:
            continue

        received_ids: set[str] = set()
        while idx < total and messages[idx].role == "tool":
            tool_msg = messages[idx]
            reconciled.append(tool_msg)
            if tool_msg.tool_call_id:
                received_ids.add(tool_msg.tool_call_id)
            idx += 1

        for tc in msg.tool_calls:
            if tc.id not in received_ids:
                reconciled.append(
                    ChatMessage(
                        role="tool",
                        content=INTERRUPTED_TOOL_PAYLOAD,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
    return reconciled


def _truncate_title(text: str, max_len: int = 60) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "新对话"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _extract_frozen_at(
    frozen_objects: Mapping[str, Mapping[str, Any]],
    fallback_dt: datetime | None,
) -> str | None:
    for snap in frozen_objects.values():
        val = snap.get("frozen_at")
        if isinstance(val, str) and val.strip():
            return val
    return fallback_dt.isoformat() if fallback_dt is not None else None


class InMemorySessionStore:
    """In-memory SessionStore supporting optimistic locking and lossless turns for tests/evals."""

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
            pending_tool_call_id=state.pending_tool_call_id,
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
            pending_tool_call_id=state.pending_tool_call_id,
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
            title = _truncate_title(turn_records[0].user_question) if turn_records else "新对话"
            items.append(
                {
                    "session_id": sid,
                    "title": title,
                    "domain_code": st.domain_code,
                    "turn_count": len(turn_records),
                    "has_reports": any(bool(t.report_blocks) for t in turn_records),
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
                    else _truncate_title(rec.user_question)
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
                            "frozen_at": _extract_frozen_at(rec.frozen_objects, created_dt),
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


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """Structured end-to-end outcome of one AgentRunner turn."""

    answer: str
    session_id: str
    events: tuple[AgentEvent, ...]
    data_objects: tuple[DataObjectMeta, ...]
    materialized_objects: tuple[MaterializedDataObject, ...]
    grounding_passed: bool
    grounding_retries: int
    grounding_fallback_used: bool
    grounding_ungrounded_numbers: tuple[str, ...]
    brake_triggered: BrakeReason | None
    steps: int
    sql_attempts: int
    sql_first_pass_ok: bool | None
    sql_self_healed: bool
    executed_sqls: tuple[dict[str, Any], ...]
    tool_trace: tuple[dict[str, Any], ...]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    grounding_severity: GroundingSeverity = "pass"
    report_blocks: tuple[Mapping[str, Any], ...] = ()


def _json_safe_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _serialize_column_display_meta(col: ColumnDisplayMeta) -> dict[str, Any]:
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


def _select_non_empty_leaf_objects(
    mats: Sequence[MaterializedDataObject],
) -> list[MaterializedDataObject]:
    non_empty = [m for m in mats if m.meta.row_count > 0 or len(m.rows) > 0]
    if not non_empty:
        return []
    parent_ids = {pid for m in mats for pid in m.meta.parent_obj_ids}
    leaves = [m for m in non_empty if m.meta.obj_id not in parent_ids]
    return leaves or non_empty


def _build_frozen_objects(
    referenced_obj_ids: Sequence[str],
    mats_by_id: Mapping[str, MaterializedDataObject],
    guardrail_context: GuardrailContext,
    *,
    frozen_at_iso: str,
) -> dict[str, dict[str, Any]]:
    frozen: dict[str, dict[str, Any]] = {}
    for oid in dict.fromkeys(referenced_obj_ids):
        mat = mats_by_id.get(oid)
        if mat is None:
            continue
        value_labels: dict[str, dict[str, str]] = {}
        for col in mat.meta.columns:
            if col.table_ref and col.column_name:
                anchors = guardrail_context.value_anchors_by_col.get(
                    (col.table_ref, col.column_name.casefold()), ()
                )
                if anchors:
                    value_labels[col.key] = {a.raw_value: a.label for a in anchors}
        frozen[oid] = {
            "frozen_at": frozen_at_iso,
            "columns": [_serialize_column_display_meta(c) for c in mat.meta.columns],
            "rows": [{str(k): _json_safe_value(v) for k, v in row.items()} for row in mat.rows],
            "value_labels": value_labels,
            "row_count": len(mat.rows),
            "is_truncated": mat.meta.is_truncated,
            "lane": mat.meta.lane,
            "yellow_reasons": list(mat.meta.yellow_reasons),
            "sql": mat.meta.sql,
        }
    return frozen


def _parse_tool_arguments(raw_args: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"工具参数不是合法 JSON: {exc.msg}") from None
    if not isinstance(parsed, dict):
        raise ToolArgumentError("工具参数 JSON 顶层必须为对象")
    return parsed


def _build_grounding_retry_message(ungrounded: Sequence[str], *, has_data: bool) -> str:
    listed = "、".join(ungrounded[:10])
    if has_data:
        return (
            f"数字溯源核查未通过：以下数字无法从本轮实查结果表溯源 -> {listed}。\n"
            "请严格只引用本轮查询结果中的精确数值（切勿对 ROI/CTR/CVR/LTV/留存率等不可加比率"
            "做求和或求平均，也勿编造未查出的数值），重新输出最终回答；"
            "如需额外汇总请改用 `run_warehouse_sql` 计算。"
        )
    return (
        f"数字溯源核查未通过：本轮尚未成功执行数仓查询，以下业务数字缺乏数据依据 -> {listed}。\n"
        "请先通过检索与 `run_warehouse_sql` 查询真实数据后再回答；"
        "若因权限或口径限制无法查询，请诚实说明原因且不要编造任何业务数字。"
    )


def _compute_sql_attribution(
    executed_sqls: Sequence[dict[str, Any]],
) -> tuple[int, bool | None, bool]:
    attempts = len(executed_sqls)
    if attempts == 0:
        return 0, None, False
    first_ok = executed_sqls[0].get("status") == "ok"
    had_failure = any(item.get("status") != "ok" for item in executed_sqls)
    had_success = any(item.get("status") == "ok" for item in executed_sqls)
    return attempts, first_ok, (had_failure and had_success)


class AgentRunner:
    """Minimal transparent async Agent loop (zero LangGraph, zero direct DB/HTTP coupling)."""

    def __init__(
        self,
        *,
        router: ModelRouter,
        ports: AgentPorts,
        policy: FastPolicy | None = None,
        session_store: SessionStore | None = None,
        max_sql_rows: int = 10_000,
        parquet_ttl_hours: int = 24,
    ) -> None:
        self._router = router
        self._ports = ports
        self._policy = policy or FastPolicy()
        self._session_store: SessionStore = session_store or InMemorySessionStore()
        self._max_sql_rows = max_sql_rows
        self._parquet_ttl_hours = parquet_ttl_hours

    async def run(
        self,
        question: str,
        *,
        access_scope: AccessScope,
        domain_code: str | None = None,
        reference_date: date | None = None,
        session_id: str | None = None,
        actor: str = "default",
        enable_visualization: bool = False,
        on_event: Callable[[AgentEvent], Awaitable[None] | None] | None = None,
    ) -> AgentRunResult:
        """Execute one Agent turn end to end with multi-turn resume and DuckDB support."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValueError("提问内容不能为空")

        active_tools = (
            (*TOOL_DEFINITIONS, RENDER_REPORT_BLOCK_TOOL_DEFINITION)
            if enable_visualization
            else TOOL_DEFINITIONS
        )
        turn_policy = (
            replace(self._policy, max_steps=max(self._policy.max_steps, 14))
            if enable_visualization
            else self._policy
        )

        ref_date = (
            reference_date if reference_date is not None else datetime.now(DEFAULT_TIMEZONE).date()
        )
        reference_now = datetime(
            ref_date.year,
            ref_date.month,
            ref_date.day,
            23,
            59,
            59,
            tzinfo=DEFAULT_TIMEZONE,
        )
        now_utc = datetime.now(UTC)
        scope_hash = compute_access_scope_hash(access_scope)
        sid = session_id or uuid.uuid4().hex
        state = await self._session_store.load(sid)
        scope_drifted = False
        eligible_hist_objects: list[DataObjectMeta] = []

        if state is None:
            state = SessionState(
                session_id=sid,
                actor=actor,
                domain_code=domain_code,
                version=0,
                access_scope_hash=scope_hash,
            )
            effective_domain = domain_code
            initial_ctx = GuardrailContext(
                access_scope=access_scope,
                domain_code=effective_domain,
                reference_now=reference_now,
            )
        else:
            if state.actor != actor:
                raise ForbiddenError("无权继续其他用户的会话")
            if (
                domain_code is not None
                and state.domain_code is not None
                and state.domain_code != domain_code
            ):
                raise ValueError(
                    f"会话 '{sid}' 已锁定业务模块 '{state.domain_code}'，"
                    f"当前版本不支持在同会话内切换至模块 '{domain_code}'"
                )
            state.status = "active"
            effective_domain = state.domain_code or domain_code
            scope_drifted = (
                state.access_scope_hash is not None and state.access_scope_hash != scope_hash
            )

            if effective_domain and state.visible_table_refs:
                initial_ctx = await self._ports.rebuild_guardrail_context(
                    effective_domain,
                    state.visible_table_refs,
                    access_scope=access_scope,
                    reference_now=reference_now,
                )
            else:
                initial_ctx = GuardrailContext(
                    access_scope=access_scope,
                    domain_code=effective_domain,
                    reference_now=reference_now,
                )

            # Directly invalidate expired/day-rolled/watermark-drifted Parquets and clean up files.
            tracked_refs = sorted(
                {
                    ref
                    for obj in state.data_objects
                    if obj.invalidated_at is None
                    for ref in (*obj.referenced_tables, *obj.watermark_snapshot.keys())
                }
            )
            live_watermarks = (
                await self._ports.get_current_watermarks(tracked_refs) if tracked_refs else {}
            )
            refreshed_objects: list[DataObjectMeta] = []
            for obj in state.data_objects:
                if obj.invalidated_at is not None:
                    refreshed_objects.append(obj)
                    continue
                inv_reason = check_object_invalidation_reason(
                    obj,
                    current_watermarks=live_watermarks,
                    now_utc=now_utc,
                )
                if inv_reason is not None:
                    await self._ports.delete_data_object_parquet(sid, obj.obj_id)
                    refreshed_objects.append(replace(obj, invalidated_at=now_utc))
                    continue

                # Record eligible historical objects for lazy on-demand Parquet loading.
                if not scope_drifted and (
                    obj.access_scope_hash is None or obj.access_scope_hash == scope_hash
                ):
                    eligible_hist_objects.append(obj)
                refreshed_objects.append(obj)
            state.data_objects = refreshed_objects

        if not state.messages:
            available_domains = await self._ports.list_published_domains(access_scope)
            sys_prompt = build_system_prompt(
                reference_date=ref_date,
                available_domains=available_domains,
                tools=TOOL_DEFINITIONS,
                mode=self._policy.mode,
                preferred_domain_code=effective_domain,
            )
            state.messages.append(ChatMessage(role="system", content=sys_prompt))

        active_hist_objects = [
            obj
            for obj in state.data_objects
            if obj.invalidated_at is None
            and not scope_drifted
            and (obj.access_scope_hash is None or obj.access_scope_hash == scope_hash)
        ]
        state.messages = reconcile_dangling_tool_calls(state.messages)
        turn_ctx = build_turn_context_message(
            active_hist_objects,
            scope_drifted=scope_drifted,
            enable_visualization=enable_visualization,
        )
        if turn_ctx is not None:
            state.messages.append(ChatMessage(role="user", content=turn_ctx))
            state.messages.append(
                ChatMessage(
                    role="assistant",
                    content="收到，已同步当前会话有效数据对象清单与输出模式。",
                )
            )
        state.messages.append(ChatMessage(role="user", content=cleaned_question))

        historical_materialized_cache: list[MaterializedDataObject] | None = None

        async def _ensure_historical_materialized() -> list[MaterializedDataObject]:
            nonlocal historical_materialized_cache
            if historical_materialized_cache is not None:
                return historical_materialized_cache
            loaded: list[MaterializedDataObject] = []
            missing_obj_ids: set[str] = set()
            anchors_by_col = tool_executor.guardrail_context.value_anchors_by_col
            for hist_obj in eligible_hist_objects:
                loaded_rows = await self._ports.read_data_object_rows(sid, hist_obj.obj_id)
                if loaded_rows is None:
                    if hist_obj.parquet_uri is not None:
                        missing_obj_ids.add(hist_obj.obj_id)
                    continue
                disp_rows: list[dict[str, str | None]] = []
                if hist_obj.columns:
                    for row in loaded_rows[:MAX_TOOL_PREVIEW_ROWS]:
                        disp_row: dict[str, str | None] = {}
                        for col_meta in hist_obj.columns:
                            anchors = (
                                anchors_by_col.get(
                                    (col_meta.table_ref, col_meta.column_name.casefold()), ()
                                )
                                if col_meta.table_ref and col_meta.column_name
                                else ()
                            )
                            disp_row[col_meta.key] = format_cell_display(
                                row.get(col_meta.key),
                                unit=col_meta.unit,
                                anchors=anchors,
                                is_masked=col_meta.is_masked,
                            )
                        disp_rows.append(disp_row)
                loaded.append(
                    MaterializedDataObject(
                        meta=hist_obj,
                        rows=tuple(loaded_rows),
                        display_rows=tuple(disp_rows),
                    )
                )
            if missing_obj_ids:
                state.data_objects = [
                    replace(o, invalidated_at=now_utc) if o.obj_id in missing_obj_ids else o
                    for o in state.data_objects
                ]
            historical_materialized_cache = loaded
            return loaded

        tool_executor = AgentToolExecutor(
            ports=self._ports,
            initial_context=initial_ctx,
            preferred_domain_code=effective_domain,
            max_sql_rows=self._max_sql_rows,
            session_id=sid,
            access_scope_hash=scope_hash,
            existing_objects=state.data_objects,
            parquet_ttl_hours=self._parquet_ttl_hours,
            enable_visualization=enable_visualization,
            load_historical_objects=_ensure_historical_materialized,
        )

        counters = LoopCounters()
        events: list[AgentEvent] = []

        async def _emit(event: AgentEvent) -> None:
            events.append(event)
            if on_event is not None:
                maybe = on_event(event)
                if inspect.isawaitable(maybe):
                    await maybe

        tool_trace: list[dict[str, Any]] = []
        fold_summaries: dict[str, str] = {}
        latest_data_obj_tool_call_id: str | None = None
        prior_assistant_steps = sum(1 for m in state.messages if m.role == "assistant")
        last_measured_prompt_tokens: int | None = None
        messages_at_last_measurement = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_tokens = 0
        active_model = self._router.client_for("reasoning").model_name
        eff_limit = effective_context_limit(self._router.client_for("reasoning").context_window)

        grounding_retries = 0
        grounding_passed = True
        grounding_severity: GroundingSeverity = "pass"
        grounding_fallback_used = False
        ungrounded_numbers: tuple[str, ...] = ()
        brake_triggered: BrakeReason | None = None
        final_answer = ""
        retry_draft_start_idx: int | None = None

        async def _handle_invalid_tool_args(
            tc: ChatToolCall,
            exc: ToolArgumentError,
        ) -> BrakeDecision:
            counters.consecutive_invalid_args += 1
            counters.tool_error_counts[tc.name] = counters.tool_error_counts.get(tc.name, 0) + 1
            err_content = truncate_tool_payload({"status": "error", "error": str(exc)})
            state.messages.append(
                ChatMessage(
                    role="tool",
                    content=err_content,
                    tool_call_id=tc.id,
                    name=tc.name,
                )
            )
            tool_trace.append({"step": counters.steps, "tool": tc.name, "status": "invalid_args"})
            await _emit(
                AgentEvent(
                    kind="tool_result",
                    step=counters.steps,
                    tool_name=tc.name,
                    tool_call_id=tc.id,
                    message=f"工具参数无效: {exc}",
                    data={"status": "invalid_args"},
                )
            )
            return check_hard_brakes(counters, turn_policy)

        while True:
            state.messages = reconcile_dangling_tool_calls(state.messages)
            brake = check_hard_brakes(counters, turn_policy)
            if brake.triggered:
                brake_triggered = brake.reason
                final_answer = render_deterministic_fallback(
                    tool_executor.materialized_objects,
                    reason=brake.message,
                )
                state.messages.append(ChatMessage(role="assistant", content=final_answer))
                break

            est_tokens = current_prompt_tokens(
                state.messages,
                last_measured_prompt_tokens=last_measured_prompt_tokens,
                messages_at_last_measurement=messages_at_last_measurement,
            )
            protected_ids = (
                frozenset({latest_data_obj_tool_call_id})
                if latest_data_obj_tool_call_id is not None
                else frozenset()
            )
            state.messages, did_prune = prune_old_tool_outputs(
                state.messages,
                effective_limit=eff_limit,
                estimated_tokens=est_tokens,
                protected_tool_call_ids=protected_ids,
                fold_summaries=fold_summaries,
            )
            if did_prune:
                last_measured_prompt_tokens = None
                messages_at_last_measurement = 0
                est_tokens = current_prompt_tokens(
                    state.messages,
                    last_measured_prompt_tokens=None,
                    messages_at_last_measurement=0,
                )

            if est_tokens >= int(eff_limit * LEVEL2_COMPRESS_RATIO):
                all_active_objs = [
                    obj
                    for obj in (*active_hist_objects, *tool_executor.data_object_metas)
                    if obj.invalidated_at is None
                ]
                state.messages, new_summary, did_compress = await maybe_compress_context_level2(
                    state.messages,
                    router=self._router,
                    effective_limit=eff_limit,
                    estimated_tokens=est_tokens,
                    prior_summary=state.compression_summary,
                    active_objects=all_active_objs,
                    scope_drifted=scope_drifted,
                )
                if did_compress:
                    state.compression_summary = new_summary
                    last_measured_prompt_tokens = None
                    messages_at_last_measurement = 0
                    retry_draft_start_idx = None

            next_step = counters.steps + 1
            await _emit(
                AgentEvent(
                    kind="thinking",
                    step=next_step,
                    message=f"第 {next_step} 步：正在规划分析路径",
                )
            )

            resp = await self._router.complete(
                "reasoning",
                state.messages,
                tools=active_tools,
                step_hint=prior_assistant_steps + next_step,
            )
            active_model = resp.model or active_model
            counters.steps += 1
            if resp.usage.prompt_tokens is not None:
                last_measured_prompt_tokens = resp.usage.prompt_tokens
                messages_at_last_measurement = len(state.messages)
                step_in = resp.usage.prompt_tokens
            else:
                step_in = est_tokens
            step_out = resp.usage.completion_tokens or 0
            total_prompt_tokens += step_in
            total_completion_tokens += step_out
            step_total = (
                resp.usage.total_tokens
                if resp.usage.total_tokens is not None
                else (step_in + step_out)
            )
            total_tokens += step_total

            state.messages.append(resp.message)

            if resp.message.tool_calls:
                stop_loop_reason: BrakeReason | None = None
                stop_loop_message = ""

                for tc in resp.message.tool_calls:
                    if stop_loop_reason is not None:
                        state.messages.append(
                            ChatMessage(
                                role="tool",
                                content=INTERRUPTED_TOOL_PAYLOAD,
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        continue

                    try:
                        parsed_args = _parse_tool_arguments(tc.arguments)
                    except ToolArgumentError as exc:
                        mid_brake = await _handle_invalid_tool_args(tc, exc)
                        if mid_brake.triggered:
                            stop_loop_reason = mid_brake.reason
                            stop_loop_message = mid_brake.message
                        continue

                    sig = canonical_tool_signature(tc.name, parsed_args)
                    counters.call_signature_counts[sig] = (
                        counters.call_signature_counts.get(sig, 0) + 1
                    )
                    dup_brake = check_hard_brakes(counters, turn_policy)
                    if dup_brake.triggered:
                        state.messages.append(
                            ChatMessage(
                                role="tool",
                                content=truncate_tool_payload(
                                    {"status": "blocked", "error": dup_brake.message}
                                ),
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        tool_trace.append(
                            {"step": counters.steps, "tool": tc.name, "status": "duplicate_blocked"}
                        )
                        stop_loop_reason = dup_brake.reason
                        stop_loop_message = dup_brake.message
                        continue

                    await _emit(
                        AgentEvent(
                            kind="tool_start",
                            step=counters.steps,
                            tool_name=tc.name,
                            tool_call_id=tc.id,
                            message=f"正在调用 `{tc.name}`",
                            data={"arguments": parsed_args},
                        )
                    )
                    try:
                        outcome = await tool_executor.execute(tc.name, parsed_args)
                    except ToolArgumentError as exc:
                        mid_brake = await _handle_invalid_tool_args(tc, exc)
                        if mid_brake.triggered:
                            stop_loop_reason = mid_brake.reason
                            stop_loop_message = mid_brake.message
                        continue

                    counters.consecutive_invalid_args = 0
                    if outcome.is_error:
                        counters.tool_error_counts[tc.name] = (
                            counters.tool_error_counts.get(tc.name, 0) + 1
                        )
                    if outcome.is_sql_failure:
                        counters.sql_failures += 1
                    elif (
                        tc.name in ("run_warehouse_sql", "run_duckdb_sql") and not outcome.is_error
                    ):
                        latest_data_obj_tool_call_id = tc.id

                    if outcome.fold_summary:
                        fold_summaries[tc.id] = outcome.fold_summary
                    state.messages.append(
                        ChatMessage(
                            role="tool",
                            content=outcome.content,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )
                    tool_trace.append(
                        {
                            "step": counters.steps,
                            "tool": tc.name,
                            "arguments": parsed_args,
                            "status": outcome.event_data.get("status", "ok"),
                        }
                    )
                    await _emit(
                        AgentEvent(
                            kind="tool_result",
                            step=counters.steps,
                            tool_name=tc.name,
                            tool_call_id=tc.id,
                            message=outcome.event_summary,
                            data=dict(outcome.event_data),
                        )
                    )
                    if tc.name == "render_report_block" and not outcome.is_error:
                        accepted_blocks = outcome.event_data.get("blocks")
                        if isinstance(accepted_blocks, list):
                            for blk in accepted_blocks:
                                if isinstance(blk, Mapping):
                                    await _emit(
                                        AgentEvent(
                                            kind="report_block",
                                            step=counters.steps,
                                            tool_name="render_report_block",
                                            tool_call_id=tc.id,
                                            message=f"已生成报告块：{blk.get('title', '')}",
                                            data={"block": dict(blk)},
                                        )
                                    )

                    post_brake = check_hard_brakes(counters, turn_policy)
                    if post_brake.triggered:
                        stop_loop_reason = post_brake.reason
                        stop_loop_message = post_brake.message

                if stop_loop_reason is not None:
                    brake_triggered = stop_loop_reason
                    final_answer = render_deterministic_fallback(
                        tool_executor.materialized_objects,
                        reason=stop_loop_message,
                    )
                    state.messages.append(ChatMessage(role="assistant", content=final_answer))
                    break
                continue

            # No tool calls -> candidate final answer -> 0-Token numeric grounding gate.
            candidate_text = (resp.message.content or "").strip()
            if not candidate_text:
                fallback_objs = (
                    tool_executor.materialized_objects
                    if tool_executor.materialized_objects
                    else tuple(await _ensure_historical_materialized())
                )
                final_answer = render_deterministic_fallback(
                    fallback_objs,
                    reason="模型未返回有效文本内容",
                )
                state.messages[-1] = ChatMessage(role="assistant", content=final_answer)
                break

            if tool_executor.materialized_objects:
                # Fast path: ground against current-turn objects first (zero historical disk reads).
                check = verify_answer_numbers(
                    candidate_text,
                    tool_executor.materialized_objects,
                    retrieved_constant_texts=tool_executor.retrieved_constant_texts,
                )
                if not check.passed and eligible_hist_objects:
                    hist_mats = await _ensure_historical_materialized()
                    if hist_mats:
                        check = verify_answer_numbers(
                            candidate_text,
                            (*hist_mats, *tool_executor.materialized_objects),
                            retrieved_constant_texts=tool_executor.retrieved_constant_texts,
                        )
                display_fallback_objects = tool_executor.materialized_objects
                has_grounding_data = True
            else:
                hist_mats = await _ensure_historical_materialized() if eligible_hist_objects else []
                check = verify_answer_numbers(
                    candidate_text,
                    hist_mats,
                    retrieved_constant_texts=tool_executor.retrieved_constant_texts,
                )
                display_fallback_objects = tuple(hist_mats)
                has_grounding_data = bool(hist_mats)

            if check.passed:
                grounding_passed = True
                grounding_severity = "pass"
                ungrounded_numbers = ()
                final_answer = candidate_text
                if retry_draft_start_idx is not None:
                    has_intervening_tools = any(
                        m.role == "tool" for m in state.messages[retry_draft_start_idx:]
                    )
                    if not has_intervening_tools:
                        state.messages[retry_draft_start_idx:] = [
                            ChatMessage(role="assistant", content=final_answer)
                        ]
                break

            ungrounded_numbers = check.ungrounded_numbers
            if (
                grounding_retries < turn_policy.max_grounding_retries
                and counters.steps < turn_policy.max_steps
            ):
                if retry_draft_start_idx is None:
                    retry_draft_start_idx = len(state.messages) - 1
                grounding_retries += 1
                state.messages.append(
                    ChatMessage(
                        role="user",
                        content=_build_grounding_retry_message(
                            ungrounded_numbers,
                            has_data=has_grounding_data,
                        ),
                    )
                )
                continue

            grounding_passed = False
            grounding_severity = check.severity
            if check.severity == "hard_block" or not display_fallback_objects:
                grounding_fallback_used = True
                final_answer = render_deterministic_fallback(
                    display_fallback_objects,
                    reason="正文存在高危未溯源或不可加误算数值，已自动切换为确定性实查结果",
                )
            else:
                grounding_fallback_used = False
                final_answer = candidate_text + render_soft_grounding_appendix(
                    display_fallback_objects,
                    ungrounded_numbers,
                )
            if retry_draft_start_idx is not None and not any(
                m.role == "tool" for m in state.messages[retry_draft_start_idx:]
            ):
                state.messages[retry_draft_start_idx:] = [
                    ChatMessage(role="assistant", content=final_answer)
                ]
            else:
                state.messages[-1] = ChatMessage(role="assistant", content=final_answer)
            break

        report_blocks_list: list[dict[str, Any]] = [
            b.model_dump(mode="json") for b in tool_executor.report_blocks
        ]
        if enable_visualization and not report_blocks_list:
            candidate_leaves = _select_non_empty_leaf_objects(tool_executor.materialized_objects)
            if not candidate_leaves and eligible_hist_objects:
                candidate_leaves = _select_non_empty_leaf_objects(
                    await _ensure_historical_materialized()
                )
            if candidate_leaves:
                target_obj = candidate_leaves[-1]
                fb_block = TableReportBlock(
                    block_id="blk_fallback_1",
                    kind="table",
                    title=f"查询结果明细（{target_obj.meta.obj_id}）",
                    obj_id=target_obj.meta.obj_id,
                )
                fb_dict = fb_block.model_dump(mode="json")
                report_blocks_list.append(fb_dict)
                await _emit(
                    AgentEvent(
                        kind="report_block",
                        step=counters.steps,
                        message=f"已自动生成交互明细表：{fb_block.title}",
                        data={"block": fb_dict},
                    )
                )

        frozen_objects: dict[str, dict[str, Any]] = {}
        if report_blocks_list:
            mats_by_id: dict[str, MaterializedDataObject] = {
                m.meta.obj_id: m for m in tool_executor.materialized_objects
            }
            referenced_ids = list(dict.fromkeys(str(b["obj_id"]) for b in report_blocks_list))
            if any(oid not in mats_by_id for oid in referenced_ids) and eligible_hist_objects:
                for hm in await _ensure_historical_materialized():
                    mats_by_id.setdefault(hm.meta.obj_id, hm)
            frozen_objects = _build_frozen_objects(
                referenced_ids,
                mats_by_id,
                tool_executor.guardrail_context,
                frozen_at_iso=datetime.now(UTC).isoformat(),
            )

        state.domain_code = tool_executor.guardrail_context.domain_code or state.domain_code
        state.visible_table_refs = sorted(
            set(state.visible_table_refs) | set(tool_executor.guardrail_context.tables.keys())
        )
        state.access_scope_hash = scope_hash
        state.data_objects.extend(tool_executor.data_object_metas)
        state.pending_turn = SessionTurnRecord(
            turn_index=state.turn_count + 1,
            user_question=cleaned_question,
            assistant_answer=final_answer,
            grounding_severity=grounding_severity,
            produced_obj_ids=tuple(m.obj_id for m in tool_executor.data_object_metas),
            tool_trace=tuple(tool_trace),
            token_usage={
                "prompt_tokens": total_prompt_tokens,
                "completion_tokens": total_completion_tokens,
                "total_tokens": total_tokens,
            },
            created_at=datetime.now(UTC),
            report_blocks=tuple(report_blocks_list),
            frozen_objects=frozen_objects,
        )
        state.status = "completed"
        await self._session_store.save(state)

        await _emit(
            AgentEvent(
                kind="final",
                step=counters.steps,
                message=final_answer,
                data={
                    "session_id": sid,
                    "report_blocks": list(report_blocks_list),
                    "data_objects": [m.obj_id for m in tool_executor.data_object_metas],
                    "grounding_passed": grounding_passed,
                    "grounding_severity": grounding_severity,
                    "grounding_retries": grounding_retries,
                    "grounding_fallback_used": grounding_fallback_used,
                    "brake_triggered": brake_triggered,
                },
            )
        )
        sql_attempts, sql_first_pass_ok, sql_self_healed = _compute_sql_attribution(
            tool_executor.executed_sqls
        )
        return AgentRunResult(
            answer=final_answer,
            session_id=sid,
            events=tuple(events),
            data_objects=tool_executor.data_object_metas,
            materialized_objects=tool_executor.materialized_objects,
            grounding_passed=grounding_passed,
            grounding_retries=grounding_retries,
            grounding_fallback_used=grounding_fallback_used,
            grounding_ungrounded_numbers=ungrounded_numbers,
            brake_triggered=brake_triggered,
            steps=counters.steps,
            sql_attempts=sql_attempts,
            sql_first_pass_ok=sql_first_pass_ok,
            sql_self_healed=sql_self_healed,
            executed_sqls=tool_executor.executed_sqls,
            tool_trace=tuple(tool_trace),
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            total_tokens=total_tokens,
            model=active_model,
            grounding_severity=grounding_severity,
            report_blocks=tuple(report_blocks_list),
        )
