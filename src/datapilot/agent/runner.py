"""Business-agnostic async Agent orchestration loop, reconciliation, and memory SessionStore."""

from __future__ import annotations

import inspect
import json
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from datapilot.agent.budget import (
    LEVEL2_COMPRESS_RATIO,
    MAX_TOOL_PREVIEW_ROWS,
    _is_real_user_turn,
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
    select_non_empty_leaf_objects,
    verify_answer_numbers,
)
from datapilot.agent.judge import (
    build_judge_revision_prompt,
    extract_semantic_evidence_from_messages,
    run_self_judge,
)
from datapilot.agent.memory_store import InMemorySessionStore
from datapilot.agent.policy import (
    BrakeDecision,
    BrakeReason,
    DeepPolicy,
    FastPolicy,
    HarnessPolicy,
    LoopCounters,
    canonical_tool_signature,
    check_hard_brakes,
)
from datapilot.agent.prompts import build_system_prompt
from datapilot.agent.tools import (
    ASK_USER_TOOL_DEFINITION,
    RENDER_REPORT_BLOCK_TOOL_DEFINITION,
    TOOL_DEFINITIONS,
    AgentPorts,
    AgentToolExecutor,
    ToolArgumentError,
    parse_ask_user_arguments,
)
from datapilot.core.contracts import (
    SHANGHAI_TZ,
    AgentEvent,
    ChatMessage,
    ChatToolCall,
    DataObjectMeta,
    ExecutionMode,
    JudgeReview,
    PendingAsk,
    SessionState,
    SessionStatus,
    SessionStore,
    SessionTurnRecord,
    check_object_invalidation_reason,
    serialize_column_display_meta,
    serialize_judge_review,
    serialize_pending_ask,
)
from datapilot.core.errors import ForbiddenError, NotFoundError
from datapilot.core.visualization import TableReportBlock
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.data.guardrails.translator import format_cell_display
from datapilot.llm.chat import ModelRouter, ToolDefinition
from datapilot.observability import bind_log_context, bound_log_context, get_logger
from datapilot.semantic.retriever import AccessScope, compute_access_scope_hash

logger = get_logger(__name__)

DEFAULT_TIMEZONE = SHANGHAI_TZ
INTERRUPTED_TOOL_PAYLOAD = json.dumps(
    {
        "status": "interrupted",
        "message": "上次执行因服务中断未完成，未产出数据，请按需重试",
    },
    ensure_ascii=False,
)
CANCELLED_ASK_TOOL_PAYLOAD = json.dumps(
    {
        "status": "interrupted",
        "message": "用户取消了本次深度分析大纲确认，请等待用户的新指令",
    },
    ensure_ascii=False,
)

__all__ = [
    "AgentRunResult",
    "AgentRunner",
    "CANCELLED_ASK_TOOL_PAYLOAD",
    "DEFAULT_TIMEZONE",
    "INTERRUPTED_TOOL_PAYLOAD",
    "InMemorySessionStore",
    "cancel_pending_ask",
    "reconcile_dangling_tool_calls",
]


def reconcile_dangling_tool_calls(
    messages: Sequence[ChatMessage],
    *,
    exempt_tool_call_ids: frozenset[str] = frozenset(),
    interrupted_payload: str = INTERRUPTED_TOOL_PAYLOAD,
) -> list[ChatMessage]:
    """Ensure every historical assistant tool_call_id has a matching role='tool' receipt.

    Missing receipts receive a synthetic status='interrupted' tool message right after any
    existing sibling tool results, preserving completed sibling outcomes and preventing HTTP 400.
    Tool call IDs in exempt_tool_call_ids (e.g. active waiting_user ask_user calls) are preserved.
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
            if tc.id not in received_ids and tc.id not in exempt_tool_call_ids:
                reconciled.append(
                    ChatMessage(
                        role="tool",
                        content=interrupted_payload,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
    return reconciled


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
    status: SessionStatus = "completed"
    pending_ask: PendingAsk | None = None
    judge_review: JudgeReview | None = None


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
            "columns": [serialize_column_display_meta(c) for c in mat.meta.columns],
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


async def cancel_pending_ask(
    session_store: SessionStore,
    session_id: str,
    *,
    actor: str = "default",
) -> SessionState:
    """Cancel an active waiting_user ask_user pause cleanly without requiring LLM config."""
    state = await session_store.load(session_id)
    if state is None:
        raise NotFoundError(f"会话 '{session_id}' 不存在")
    if state.actor != actor:
        raise ForbiddenError("无权操作其他用户的会话")
    if state.status != "waiting_user" and state.pending_ask is None:
        return state
    state.messages = reconcile_dangling_tool_calls(
        state.messages,
        interrupted_payload=CANCELLED_ASK_TOOL_PAYLOAD,
    )
    state.pending_ask = None
    state.status = "active"
    state.pending_turn = None
    await session_store.save(state)
    return state


class AgentRunner:
    """Minimal transparent async Agent loop (zero LangGraph, zero direct DB/HTTP coupling)."""

    def __init__(
        self,
        *,
        router: ModelRouter,
        ports: AgentPorts,
        session_store: SessionStore | None = None,
        max_sql_rows: int = 10_000,
        parquet_ttl_hours: int = 24,
    ) -> None:
        self._router = router
        self._ports = ports
        self._session_store: SessionStore = session_store or InMemorySessionStore()
        self._max_sql_rows = max_sql_rows
        self._parquet_ttl_hours = parquet_ttl_hours

    async def cancel_pending_ask(self, session_id: str, *, actor: str = "default") -> SessionState:
        """Cancel an active waiting_user ask_user pause cleanly, closing the dangling tool call."""
        return await cancel_pending_ask(self._session_store, session_id, actor=actor)

    async def run(
        self,
        question: str,
        *,
        access_scope: AccessScope,
        domain_code: str | None = None,
        reference_date: date | None = None,
        session_id: str | None = None,
        actor: str = "default",
        mode: ExecutionMode = "fast",
        enable_visualization: bool = True,
        force_visualization: bool = False,
        on_event: Callable[[AgentEvent], Awaitable[None] | None] | None = None,
    ) -> AgentRunResult:
        """Execute one Agent turn with multi-turn resume, DuckDB, HITL, and Self-Judge."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValueError("提问内容不能为空")

        sid = session_id or uuid.uuid4().hex
        counters = LoopCounters()
        turn_started = time.perf_counter()
        with bound_log_context(session_id=sid, actor=actor, mode=mode):
            try:
                result = await self._run_turn(
                    cleaned_question=cleaned_question,
                    sid=sid,
                    counters=counters,
                    access_scope=access_scope,
                    domain_code=domain_code,
                    reference_date=reference_date,
                    actor=actor,
                    mode=mode,
                    enable_visualization=enable_visualization,
                    force_visualization=force_visualization,
                    on_event=on_event,
                )
            except Exception as exc:
                logger.error(
                    "agent.turn.failed",
                    step=counters.steps,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    duration_ms=round((time.perf_counter() - turn_started) * 1000.0, 2),
                    exc_info=True,
                )
                raise

            logger.info(
                "agent.turn.done",
                status=result.status,
                steps=result.steps,
                model=result.model,
                brake_triggered=result.brake_triggered,
                grounding_passed=result.grounding_passed,
                grounding_severity=result.grounding_severity,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.total_tokens,
                data_objects_count=len(result.data_objects),
                duration_ms=round((time.perf_counter() - turn_started) * 1000.0, 2),
            )
            return result

    async def _run_turn(
        self,
        *,
        cleaned_question: str,
        sid: str,
        counters: LoopCounters,
        access_scope: AccessScope,
        domain_code: str | None,
        reference_date: date | None,
        actor: str,
        mode: ExecutionMode,
        enable_visualization: bool,
        force_visualization: bool,
        on_event: Callable[[AgentEvent], Awaitable[None] | None] | None,
    ) -> AgentRunResult:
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
        state = await self._session_store.load(sid)
        scope_drifted = False
        eligible_hist_objects: list[DataObjectMeta] = []
        resumed_pending_ask: PendingAsk | None = None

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
            if state.status == "waiting_user" and state.pending_ask is not None:
                resumed_pending_ask = state.pending_ask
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
                if not scope_drifted and obj.access_scope_hash == scope_hash:
                    eligible_hist_objects.append(obj)
                refreshed_objects.append(obj)
            state.data_objects = refreshed_objects

        resumed_from_ask = resumed_pending_ask is not None
        effective_mode: ExecutionMode = (
            resumed_pending_ask.mode if resumed_pending_ask is not None else mode
        )
        effective_viz = (
            resumed_pending_ask.enable_visualization
            if resumed_pending_ask is not None
            else (enable_visualization or force_visualization)
        )
        turn_question_for_record = (
            resumed_pending_ask.turn_question
            if resumed_pending_ask is not None
            else cleaned_question
        )
        ask_user_reply = cleaned_question if resumed_from_ask else None
        allow_ask_user = effective_mode == "deep" and not resumed_from_ask

        def _build_active_tools(*, include_ask_user: bool) -> tuple[ToolDefinition, ...]:
            tools_list: list[ToolDefinition] = list(TOOL_DEFINITIONS)
            if effective_viz:
                tools_list.append(RENDER_REPORT_BLOCK_TOOL_DEFINITION)
            if include_ask_user:
                tools_list.append(ASK_USER_TOOL_DEFINITION)
            return tuple(tools_list)

        active_tools = _build_active_tools(include_ask_user=allow_ask_user)
        turn_policy: HarnessPolicy = (
            DeepPolicy()
            if effective_mode == "deep"
            else FastPolicy(max_steps=14 if effective_viz else 12)
        )
        bind_log_context(mode=effective_mode)
        logger.info(
            "agent.turn.start",
            domain_code=effective_domain,
            question=turn_question_for_record,
            enable_visualization=effective_viz,
            resumed_from_ask=resumed_from_ask,
        )

        if not state.messages:
            available_domains = await self._ports.list_published_domains(access_scope)
            sys_prompt = build_system_prompt(
                reference_date=ref_date,
                available_domains=available_domains,
                tools=TOOL_DEFINITIONS,
                preferred_domain_code=effective_domain,
            )
            state.messages.append(ChatMessage(role="system", content=sys_prompt))

        active_hist_objects = [
            obj
            for obj in state.data_objects
            if obj.invalidated_at is None
            and not scope_drifted
            and obj.access_scope_hash == scope_hash
        ]

        if resumed_pending_ask is not None:
            state.messages = reconcile_dangling_tool_calls(
                state.messages,
                exempt_tool_call_ids=frozenset({resumed_pending_ask.tool_call_id}),
            )
            ask_receipt: dict[str, Any] = {"status": "answered", "user_reply": cleaned_question}
            if scope_drifted:
                ask_receipt["notice"] = (
                    "注意：当前请求权限范围较暂停前已变更，历史旧数据对象不可复用，请按当前权限重新查数。"
                )
            state.messages.append(
                ChatMessage(
                    role="tool",
                    tool_call_id=resumed_pending_ask.tool_call_id,
                    name="ask_user",
                    content=json.dumps(ask_receipt, ensure_ascii=False),
                )
            )
            state.pending_ask = None
        else:
            state.messages = reconcile_dangling_tool_calls(state.messages)
            turn_ctx = build_turn_context_message(
                active_hist_objects,
                scope_drifted=scope_drifted,
                enable_visualization=effective_viz,
                mode=effective_mode,
                allow_ask_user=allow_ask_user,
                force_visualization=force_visualization,
            )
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
            enable_visualization=effective_viz,
            load_historical_objects=_ensure_historical_materialized,
        )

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
        has_substantive_tools = False
        if resumed_from_ask:
            for prev_msg in reversed(state.messages):
                if prev_msg.role == "user" and _is_real_user_turn(prev_msg):
                    break
                if prev_msg.role == "tool" and prev_msg.name in (
                    "retrieve_context",
                    "expand_table",
                    "run_warehouse_sql",
                    "run_duckdb_sql",
                ):
                    has_substantive_tools = True
                    break
        judge_revisions_used = 0
        in_judge_revision = False
        judge_revision_rolled_back = False
        revision_cleared_stale_blocks = False
        revision_start_step = 0
        pre_revision_mat_count = 0
        pre_revision_answer = ""
        pre_revision_grounding: tuple[bool, GroundingSeverity, bool, tuple[str, ...]] = (
            True,
            "pass",
            False,
            (),
        )
        active_judge_review: JudgeReview | None = None
        paused_pending_ask: PendingAsk | None = None

        def _rollback_judge_revision(summary_reason: str) -> None:
            nonlocal final_answer, grounding_passed, grounding_severity
            nonlocal grounding_fallback_used, ungrounded_numbers
            nonlocal active_judge_review, judge_revision_rolled_back
            final_answer = pre_revision_answer
            (
                grounding_passed,
                grounding_severity,
                grounding_fallback_used,
                ungrounded_numbers,
            ) = pre_revision_grounding
            tool_executor.rollback_judge_revision()
            judge_revision_rolled_back = True
            if active_judge_review is not None:
                active_judge_review = replace(
                    active_judge_review,
                    status="caveat_only",
                    revised=False,
                    revision_steps=counters.steps - revision_start_step,
                    summary=summary_reason,
                )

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
                if in_judge_revision and pre_revision_answer:
                    _rollback_judge_revision(
                        "返工触达步数上限，已保留原经 0-Token 核查报告，请结合审稿意见核对"
                    )
                else:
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
                state.messages, new_summary, did_compress = await maybe_compress_context_level2(
                    state.messages,
                    router=self._router,
                    effective_limit=eff_limit,
                    estimated_tokens=est_tokens,
                    prior_summary=state.compression_summary,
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
                non_ask_calls = [tc for tc in resp.message.tool_calls if tc.name != "ask_user"]
                ask_calls = [tc for tc in resp.message.tool_calls if tc.name == "ask_user"]

                for tc in non_ask_calls:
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
                    step_started = time.perf_counter()
                    try:
                        outcome = await tool_executor.execute(tc.name, parsed_args)
                    except ToolArgumentError as exc:
                        logger.warning(
                            "agent.step.done",
                            step=counters.steps,
                            tool=tc.name,
                            status="invalid_args",
                            is_error=True,
                            error=str(exc),
                            duration_ms=round((time.perf_counter() - step_started) * 1000.0, 2),
                        )
                        mid_brake = await _handle_invalid_tool_args(tc, exc)
                        if mid_brake.triggered:
                            stop_loop_reason = mid_brake.reason
                            stop_loop_message = mid_brake.message
                        continue

                    step_duration_ms = round((time.perf_counter() - step_started) * 1000.0, 2)
                    step_status = str(outcome.event_data.get("status", "ok"))
                    if outcome.is_error:
                        logger.warning(
                            "agent.step.done",
                            step=counters.steps,
                            tool=tc.name,
                            status=step_status,
                            is_error=True,
                            duration_ms=step_duration_ms,
                        )
                    else:
                        logger.info(
                            "agent.step.done",
                            step=counters.steps,
                            tool=tc.name,
                            status=step_status,
                            is_error=False,
                            duration_ms=step_duration_ms,
                        )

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
                    if tc.name in (
                        "retrieve_context",
                        "expand_table",
                        "run_warehouse_sql",
                        "run_duckdb_sql",
                    ):
                        has_substantive_tools = True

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
                        replaced_prev = bool(outcome.event_data.get("replaced_previous", False))
                        if isinstance(accepted_blocks, list):
                            for blk_idx, blk in enumerate(accepted_blocks):
                                if isinstance(blk, Mapping):
                                    await _emit(
                                        AgentEvent(
                                            kind="report_block",
                                            step=counters.steps,
                                            tool_name="render_report_block",
                                            tool_call_id=tc.id,
                                            message=f"已生成报告块：{blk.get('title', '')}",
                                            data={
                                                "block": dict(blk),
                                                "replace_previous": replaced_prev and blk_idx == 0,
                                            },
                                        )
                                    )

                    post_brake = check_hard_brakes(counters, turn_policy)
                    if post_brake.triggered:
                        stop_loop_reason = post_brake.reason
                        stop_loop_message = post_brake.message

                if ask_calls:
                    if stop_loop_reason is not None:
                        for ask_tc in ask_calls:
                            state.messages.append(
                                ChatMessage(
                                    role="tool",
                                    content=INTERRUPTED_TOOL_PAYLOAD,
                                    tool_call_id=ask_tc.id,
                                    name=ask_tc.name,
                                )
                            )
                    else:
                        primary_ask_tc = ask_calls[0]
                        for extra_tc in ask_calls[1:]:
                            state.messages.append(
                                ChatMessage(
                                    role="tool",
                                    content=INTERRUPTED_TOOL_PAYLOAD,
                                    tool_call_id=extra_tc.id,
                                    name=extra_tc.name,
                                )
                            )
                        if not allow_ask_user or in_judge_revision:
                            err_text = "当前模式或阶段不允许调用 ask_user，请直接继续分析并输出结论"
                            state.messages.append(
                                ChatMessage(
                                    role="tool",
                                    content=truncate_tool_payload(
                                        {"status": "error", "error": err_text}
                                    ),
                                    tool_call_id=primary_ask_tc.id,
                                    name="ask_user",
                                )
                            )
                            tool_trace.append(
                                {
                                    "step": counters.steps,
                                    "tool": "ask_user",
                                    "status": "disallowed",
                                }
                            )
                        else:
                            try:
                                raw_ask_args = _parse_tool_arguments(primary_ask_tc.arguments)
                                ask_q, ask_outline, ask_options = parse_ask_user_arguments(
                                    raw_ask_args
                                )
                            except ToolArgumentError as exc:
                                mid_brake = await _handle_invalid_tool_args(primary_ask_tc, exc)
                                if mid_brake.triggered:
                                    stop_loop_reason = mid_brake.reason
                                    stop_loop_message = mid_brake.message
                            else:
                                paused_pending_ask = PendingAsk(
                                    tool_call_id=primary_ask_tc.id,
                                    turn_question=turn_question_for_record,
                                    question=ask_q,
                                    mode=effective_mode,
                                    enable_visualization=effective_viz,
                                    outline=ask_outline,
                                    options=ask_options,
                                    created_at=datetime.now(UTC),
                                )
                                tool_trace.append(
                                    {
                                        "step": counters.steps,
                                        "tool": "ask_user",
                                        "arguments": raw_ask_args,
                                        "status": "waiting_user",
                                    }
                                )
                                break

                if stop_loop_reason is not None:
                    brake_triggered = stop_loop_reason
                    if in_judge_revision and pre_revision_answer:
                        _rollback_judge_revision(
                            "返工触发硬刹车，已保留原经 0-Token 核查报告，请结合审稿意见核对"
                        )
                    else:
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
                if in_judge_revision and pre_revision_answer:
                    _rollback_judge_revision(
                        "返工未返回有效文本，已保留原经 0-Token 核查报告，请结合审稿意见核对"
                    )
                else:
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
            else:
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

            if grounding_passed:
                logger.info(
                    "agent.grounding.done",
                    passed=True,
                    severity=grounding_severity,
                    retries=grounding_retries,
                    fallback_used=False,
                )
            else:
                logger.warning(
                    "agent.grounding.done",
                    passed=False,
                    severity=grounding_severity,
                    retries=grounding_retries,
                    fallback_used=grounding_fallback_used,
                    ungrounded_count=len(ungrounded_numbers),
                )

            # Deep-mode post-0-Token fresh-context Self-Judge (at most 1 revision round <= 5 steps).
            should_run_judge = (
                effective_mode == "deep"
                and not in_judge_revision
                and judge_revisions_used == 0
                and not grounding_fallback_used
                and has_substantive_tools
            )
            if should_run_judge:
                await _emit(
                    AgentEvent(
                        kind="judge_start",
                        step=counters.steps,
                        message="正在由独立裁判核查报告口径、SQL 与证据链",
                    )
                )
                judge_objs: list[MaterializedDataObject] = list(tool_executor.materialized_objects)
                draft_blocks = [b.model_dump(mode="json") for b in tool_executor.report_blocks]
                present_obj_ids = {m.meta.obj_id for m in judge_objs}
                needed_obj_ids = {str(b.get("obj_id") or "").strip() for b in draft_blocks} | {
                    pid for m in judge_objs for pid in m.meta.parent_obj_ids
                }
                if eligible_hist_objects and (
                    not judge_objs
                    or resumed_from_ask
                    or any(nid and nid not in present_obj_ids for nid in needed_obj_ids)
                ):
                    for hm in await _ensure_historical_materialized():
                        if hm.meta.obj_id not in present_obj_ids:
                            judge_objs.append(hm)
                            present_obj_ids.add(hm.meta.obj_id)
                semantic_evidence = extract_semantic_evidence_from_messages(state.messages)
                judge_started = time.perf_counter()
                judge_review, judge_usage = await run_self_judge(
                    router=self._router,
                    question=turn_question_for_record,
                    reference_date=ref_date,
                    ask_reply=ask_user_reply,
                    semantic_evidence=semantic_evidence,
                    data_objects=judge_objs,
                    draft_answer=final_answer,
                    report_blocks=draft_blocks,
                )
                judge_duration_ms = round((time.perf_counter() - judge_started) * 1000.0, 2)
                if judge_review.status in ("revise", "degraded"):
                    logger.warning(
                        "agent.judge.done",
                        status=judge_review.status,
                        model=judge_review.model,
                        issues_count=len(judge_review.issues),
                        duration_ms=judge_duration_ms,
                    )
                else:
                    logger.info(
                        "agent.judge.done",
                        status=judge_review.status,
                        model=judge_review.model,
                        issues_count=len(judge_review.issues),
                        duration_ms=judge_duration_ms,
                    )
                total_prompt_tokens += judge_usage.prompt_tokens or 0
                total_completion_tokens += judge_usage.completion_tokens or 0
                total_tokens += judge_usage.total_tokens or (
                    (judge_usage.prompt_tokens or 0) + (judge_usage.completion_tokens or 0)
                )
                active_judge_review = judge_review
                await _emit(
                    AgentEvent(
                        kind="judge_result",
                        step=counters.steps,
                        message=judge_review.summary or "独立审稿完成",
                        data={"judge_review": serialize_judge_review(judge_review)},
                    )
                )
                if judge_review.status == "revise" and turn_policy.max_judge_revisions > 0:
                    judge_revisions_used = 1
                    in_judge_revision = True
                    revision_start_step = counters.steps
                    pre_revision_mat_count = len(tool_executor.materialized_objects)
                    pre_revision_answer = final_answer
                    pre_revision_grounding = (
                        grounding_passed,
                        grounding_severity,
                        grounding_fallback_used,
                        ungrounded_numbers,
                    )
                    turn_policy = replace(
                        turn_policy,
                        max_steps=counters.steps + turn_policy.max_judge_revision_steps,
                    )
                    allow_ask_user = False
                    active_tools = _build_active_tools(include_ask_user=False)
                    tool_executor.begin_judge_revision()
                    grounding_retries = 0
                    retry_draft_start_idx = None
                    state.messages.append(
                        ChatMessage(
                            role="user",
                            content=build_judge_revision_prompt(
                                judge_review,
                                max_steps=turn_policy.max_judge_revision_steps,
                            ),
                        )
                    )
                    continue

            if in_judge_revision and active_judge_review is not None:
                if grounding_fallback_used and pre_revision_answer:
                    _rollback_judge_revision(
                        "返工稿未通过 0-Token 核查，已保留原经 0-Token 核查报告，请结合审稿意见核对"
                    )
                    state.messages[-1] = ChatMessage(role="assistant", content=final_answer)
                else:
                    if (
                        len(tool_executor.materialized_objects) > pre_revision_mat_count
                        and tool_executor.has_pending_block_replacement
                    ):
                        revision_cleared_stale_blocks = (
                            tool_executor.clear_stale_pre_revision_blocks()
                        )
                    active_judge_review = replace(
                        active_judge_review,
                        revised=True,
                        revision_steps=counters.steps - revision_start_step,
                    )
            break

        # Handle waiting_user pause exit cleanly without appending a completed turn row.
        if paused_pending_ask is not None:
            state.domain_code = tool_executor.guardrail_context.domain_code or state.domain_code
            state.visible_table_refs = sorted(
                set(state.visible_table_refs) | set(tool_executor.guardrail_context.tables.keys())
            )
            state.access_scope_hash = scope_hash
            state.data_objects.extend(tool_executor.data_object_metas)
            state.status = "waiting_user"
            state.pending_ask = paused_pending_ask
            state.pending_turn = None
            await self._session_store.save(state)

            serialized_pa = serialize_pending_ask(paused_pending_ask)
            await _emit(
                AgentEvent(
                    kind="waiting_user",
                    step=counters.steps,
                    tool_name="ask_user",
                    tool_call_id=paused_pending_ask.tool_call_id,
                    message=paused_pending_ask.question,
                    data={"session_id": sid, "pending_ask": serialized_pa},
                )
            )
            sql_attempts, sql_first_pass_ok, sql_self_healed = _compute_sql_attribution(
                tool_executor.executed_sqls
            )
            return AgentRunResult(
                answer="",
                session_id=sid,
                events=tuple(events),
                data_objects=tool_executor.data_object_metas,
                materialized_objects=tool_executor.materialized_objects,
                grounding_passed=True,
                grounding_retries=0,
                grounding_fallback_used=False,
                grounding_ungrounded_numbers=(),
                brake_triggered=None,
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
                grounding_severity="pass",
                report_blocks=(),
                status="waiting_user",
                pending_ask=paused_pending_ask,
                judge_review=None,
            )

        report_blocks_list: list[dict[str, Any]] = [
            b.model_dump(mode="json") for b in tool_executor.report_blocks
        ]
        should_fallback_table = (
            effective_viz
            and not report_blocks_list
            and not judge_revision_rolled_back
            and (
                force_visualization
                or revision_cleared_stale_blocks
                or (effective_mode == "deep" and brake_triggered is not None)
            )
        )
        if should_fallback_table:
            fallback_pool = (
                tool_executor.materialized_objects[pre_revision_mat_count:]
                if revision_cleared_stale_blocks
                else tool_executor.materialized_objects
            )
            candidate_leaves = select_non_empty_leaf_objects(fallback_pool)
            if not candidate_leaves and eligible_hist_objects and not revision_cleared_stale_blocks:
                candidate_leaves = select_non_empty_leaf_objects(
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
                        data={
                            "block": fb_dict,
                            "replace_previous": revision_cleared_stale_blocks,
                        },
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

        serialized_judge_review = serialize_judge_review(active_judge_review)
        state.domain_code = tool_executor.guardrail_context.domain_code or state.domain_code
        state.visible_table_refs = sorted(
            set(state.visible_table_refs) | set(tool_executor.guardrail_context.tables.keys())
        )
        state.access_scope_hash = scope_hash
        state.data_objects.extend(tool_executor.data_object_metas)
        state.pending_ask = None
        state.pending_turn = SessionTurnRecord(
            turn_index=state.turn_count + 1,
            user_question=turn_question_for_record,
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
            judge_review=active_judge_review,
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
                    "judge_review": serialized_judge_review,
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
            status="completed",
            pending_ask=None,
            judge_review=active_judge_review,
        )
