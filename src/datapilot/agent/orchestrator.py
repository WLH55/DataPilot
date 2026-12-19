"""High-level AgentOrchestrator facade for turn execution, HITL resume, streaming, and audit."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from opentelemetry import trace
from opentelemetry.trace import Tracer
from pydantic import ValidationError

from datapilot.agent.context import ContextCompactor
from datapilot.agent.graph import (
    _ACTIVE_EVENT_EMITTER,
    DEFAULT_MAX_OUTLINE_REVISIONS,
    EventEmitter,
    ModeClassifier,
    build_agent_graph,
    resolve_mode,
)
from datapilot.agent.judge import VerificationPipeline
from datapilot.agent.prompt import PromptComposer
from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentGraphState,
    AgentTurnRequest,
    AgentTurnResult,
    AnalysisOutline,
    AskUserDecision,
    ChartBlockPayload,
    EntityExtractor,
    OutlineDecision,
    ProtectedWorkingMemory,
    ResolvedMode,
    SqlExecutionEventPayload,
    ToolRuntimeDeps,
    TurnStatus,
)
from datapilot.agent.tools import AgentToolExecutor
from datapilot.core.errors import DataPilotError, FailClosedError
from datapilot.core.policy import DEEP_POLICY
from datapilot.core.security import UserContext
from datapilot.observability.audit import AuditTraceRecord
from datapilot.observability.logging import bind_trace_context, clear_trace_context
from datapilot.observability.tracing import (
    ATTR_DATAPILOT_DEPT_ID,
    ATTR_DATAPILOT_ERROR_CODE,
    ATTR_DATAPILOT_MODE,
    ATTR_DATAPILOT_SESSION_ID,
    ATTR_DATAPILOT_TRACE_ID,
    ATTR_DATAPILOT_USER_ID,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    trace_span,
)

_DEFAULT_RECURSION_LIMIT = max(200, DEEP_POLICY.max_steps * 6)


def _is_table_authorized(table_fqn: str, user_context: UserContext) -> bool:
    normalized = table_fqn.strip().lower()
    if not normalized:
        return False
    if user_context.get_table_grant(normalized) is not None:
        return True
    parts = normalized.split(".")
    return len(parts) == 2 and user_context.get_table_grant(parts[1]) is not None


def _reintersect_working_memory(
    working_memory: ProtectedWorkingMemory,
    user_context: UserContext,
) -> ProtectedWorkingMemory:
    authorized_tables = tuple(
        tbl for tbl in working_memory.tables if _is_table_authorized(tbl.table_fqn, user_context)
    )
    authorized_specs = {
        fqn: spec
        for fqn, spec in working_memory.table_specs.items()
        if _is_table_authorized(fqn, user_context)
    }
    retrieved_lower = {tbl.table_fqn.strip().lower() for tbl in authorized_tables} | {
        fqn.strip().lower() for fqn in authorized_specs
    }
    authorized_visible = tuple(
        name
        for name in working_memory.visible_tables
        if _is_table_authorized(name, user_context) and name.strip().lower() in retrieved_lower
    )
    authorized_anchors = tuple(
        anchor
        for anchor in working_memory.value_anchors
        if _is_table_authorized(anchor.table_fqn, user_context)
    )
    authorized_directory = tuple(
        entry
        for entry in working_memory.catalog_directory
        if _is_table_authorized(entry.split(":", 1)[0], user_context)
    )
    return working_memory.model_copy(
        update={
            "tables": authorized_tables,
            "visible_tables": authorized_visible,
            "table_specs": authorized_specs,
            "value_anchors": authorized_anchors,
            "catalog_directory": authorized_directory,
        }
    )


def _extract_interrupt_payload(raw_output: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_interrupts = raw_output.get("__interrupt__")
    if not raw_interrupts:
        return None
    first = raw_interrupts[0]
    value = getattr(first, "value", first)
    if isinstance(value, Mapping):
        return dict(value)
    return {"value": value}


def _extract_snapshot_interrupt(snapshot: Any) -> dict[str, Any] | None:
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", None) or ()
        if interrupts:
            value = getattr(interrupts[0], "value", interrupts[0])
            if isinstance(value, Mapping):
                return dict(value)
            return {"value": value}
    values = getattr(snapshot, "values", None)
    if isinstance(values, Mapping):
        pending = values.get("pending_interrupt")
        if isinstance(pending, Mapping):
            return dict(pending)
    return None


def _normalize_resume_payload(
    pending_interrupt: Mapping[str, Any],
    resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
) -> dict[str, Any]:
    kind = str(pending_interrupt.get("kind") or "").strip()
    if kind == "outline_approval":
        if isinstance(resume_payload, OutlineDecision):
            return resume_payload.model_dump(mode="json")
        if isinstance(resume_payload, Mapping):
            try:
                return OutlineDecision.model_validate(dict(resume_payload)).model_dump(mode="json")
            except ValidationError as exc:
                raise FailClosedError(
                    "INVALID_RESUME_PAYLOAD",
                    f"Invalid outline approval decision: {exc.errors()[0]['msg']}",
                ) from exc
        raise FailClosedError(
            "INVALID_RESUME_PAYLOAD",
            "outline_approval interrupt requires an OutlineDecision or mapping payload.",
        )

    if kind == "ask_user":
        if isinstance(resume_payload, AskUserDecision):
            return resume_payload.model_dump(mode="json")
        if isinstance(resume_payload, Mapping):
            try:
                return AskUserDecision.model_validate(dict(resume_payload)).model_dump(mode="json")
            except ValidationError as exc:
                raise FailClosedError(
                    "INVALID_RESUME_PAYLOAD",
                    f"Invalid ask_user decision: {exc.errors()[0]['msg']}",
                ) from exc
        raise FailClosedError(
            "INVALID_RESUME_PAYLOAD",
            "ask_user interrupt requires an AskUserDecision or mapping payload.",
        )

    if isinstance(resume_payload, (OutlineDecision, AskUserDecision)):
        return resume_payload.model_dump(mode="json")
    return dict(resume_payload)


def _build_turn_input(request: AgentTurnRequest, trace_id: str) -> AgentGraphState:
    """Build per-turn input resetting turn counters while preserving multi-turn memory."""
    return {
        "trace_id": trace_id,
        "session_id": request.session_id,
        "question": request.question,
        "requested_mode": request.mode,
        "user_context": request.user_context.model_dump(mode="json"),
        "current_instructions": dict(request.current_instructions),
        "auto_approve_outline": request.auto_approve_outline,
        "max_context_tokens": request.max_context_tokens,
        "reference_time": (
            request.reference_time.isoformat() if request.reference_time is not None else None
        ),
        "compaction_count": 0,
        "last_compaction_tier": None,
        "loaded_skills": {},
        "answerable": True,
        "answerable_coverage": 1.0,
        "answerable_reason": "",
        "outline": None,
        "outline_approved": False,
        "outline_revision_count": 0,
        "outline_feedback": "",
        "pending_interrupt": None,
        "step_count": 0,
        "sql_retry_count": 0,
        "consecutive_invalid_args": 0,
        "tool_error_count": 0,
        "call_signature_counts": {},
        "last_call_signature": None,
        "consecutive_repeat_count": 0,
        "brake_reason": None,
        "charts": [],
        "sql_logs": [],
        "proposed_preferences": [],
        "events": [],
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "draft_answer": "",
        "answer_text": "",
        "grounding_passed": False,
        "grounding_rewrite_count": 0,
        "judge_status": "skipped",
        "judge_findings": [],
        "judge_revision_count": 0,
        "risk_banner": None,
        "status": "ok",
        "error_code": None,
        "error_message": None,
    }


def _build_turn_result(
    raw_output: Mapping[str, Any],
    *,
    fallback_trace_id: str,
    fallback_session_id: str,
) -> tuple[AgentTurnResult, ProtectedWorkingMemory]:
    interrupt_payload = _extract_interrupt_payload(raw_output)
    status: TurnStatus = (
        "interrupted" if interrupt_payload is not None else raw_output.get("status", "ok")
    )
    resolved_mode: ResolvedMode = raw_output.get("resolved_mode", "fast")
    wm = ProtectedWorkingMemory.from_state_dict(raw_output.get("working_memory"))
    charts = tuple(
        ChartBlockPayload.model_validate(item) for item in raw_output.get("charts") or ()
    )
    sql_logs = tuple(
        SqlExecutionEventPayload.model_validate(item) for item in raw_output.get("sql_logs") or ()
    )
    raw_outline = raw_output.get("outline")
    outline = AnalysisOutline.model_validate(raw_outline) if raw_outline else None
    result = AgentTurnResult(
        trace_id=str(raw_output.get("trace_id") or fallback_trace_id),
        session_id=str(raw_output.get("session_id") or fallback_session_id),
        status=status,
        mode=resolved_mode,
        answer_text=str(raw_output.get("answer_text") or ""),
        charts=charts,
        sql_logs=sql_logs,
        outline=outline,
        interrupt_payload=interrupt_payload,
        risk_banner=raw_output.get("risk_banner"),
        grounding_passed=bool(raw_output.get("grounding_passed", False)),
        judge_status=raw_output.get("judge_status", "skipped"),
        active_obj_ids=tuple(obj.obj_id for obj in wm.active_data_objects()),
        proposed_preferences=tuple(raw_output.get("proposed_preferences") or ()),
        error_code=raw_output.get("error_code"),
        brake_reason=raw_output.get("brake_reason"),
    )
    return result, wm


class AgentOrchestrator:
    """Facade wrapping the LangGraph StateGraph with streaming, OTel tracing, and audit ledger."""

    def __init__(
        self,
        deps: ToolRuntimeDeps,
        *,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        prompt_composer: PromptComposer | None = None,
        context_compactor: ContextCompactor | None = None,
        tool_executor: AgentToolExecutor | None = None,
        verification_pipeline: VerificationPipeline | None = None,
        mode_classifier: ModeClassifier | None = None,
        entity_extractor: EntityExtractor | None = None,
        tracer: Tracer | None = None,
        max_outline_revisions: int = DEFAULT_MAX_OUTLINE_REVISIONS,
    ) -> None:
        self._deps = deps
        self._checkpointer: BaseCheckpointSaver[Any] = (
            checkpointer if checkpointer is not None else InMemorySaver()
        )
        self._tracer: Tracer = tracer if tracer is not None else trace.get_tracer("datapilot.agent")
        self._graph: CompiledStateGraph[Any, Any, Any, Any] = build_agent_graph(
            deps,
            checkpointer=self._checkpointer,
            prompt_composer=prompt_composer,
            context_compactor=context_compactor,
            tool_executor=tool_executor,
            verification_pipeline=verification_pipeline,
            mode_classifier=mode_classifier,
            entity_extractor=entity_extractor,
            max_outline_revisions=max_outline_revisions,
        )

    @property
    def graph(self) -> CompiledStateGraph[Any, Any, Any, Any]:
        """Expose compiled LangGraph instance for checkpoint inspection or testing."""
        return self._graph

    @property
    def checkpointer(self) -> BaseCheckpointSaver[Any]:
        """Expose active checkpoint saver bound to this orchestrator."""
        return self._checkpointer

    def _build_config(self, session_id: str) -> Any:
        return {
            "configurable": {"thread_id": session_id},
            "recursion_limit": _DEFAULT_RECURSION_LIMIT,
        }

    async def _persist_audit_trace(
        self,
        *,
        result: AgentTurnResult,
        raw_state: Mapping[str, Any],
        working_memory: ProtectedWorkingMemory,
        user_id: str,
        dept_id: str,
        request_text: str,
        started_at: datetime,
        started_perf: float,
    ) -> None:
        if self._deps.audit_store is None:
            return
        finished_at = datetime.now(UTC)
        if finished_at < started_at:
            finished_at = started_at
        latency_ms = round((time.perf_counter() - started_perf) * 1000.0, 3)
        prompt_tokens = int(raw_state.get("prompt_tokens", 0))
        completion_tokens = int(raw_state.get("completion_tokens", 0))
        total_tokens = int(raw_state.get("total_tokens", 0)) or (prompt_tokens + completion_tokens)
        record = AuditTraceRecord(
            trace_id=result.trace_id,
            session_id=result.session_id,
            user_id=user_id,
            dept_id=dept_id,
            request_text=request_text,
            mode=result.mode,
            status=result.status,
            error_code=result.error_code,
            total_tokens=total_tokens,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            spans_json=[],
            metadata_json={
                "answerable": raw_state.get("answerable", True),
                "answerable_coverage": raw_state.get("answerable_coverage", 1.0),
                "retrieved_tables": [tbl.table_fqn for tbl in working_memory.tables],
                "retrieved_metrics": [metric.name for metric in working_memory.metrics],
                "active_obj_ids": list(result.active_obj_ids),
                "charts_count": len(result.charts),
                "sql_count": len(result.sql_logs),
                "step_count": int(raw_state.get("step_count", 0)),
                "compaction_count": int(raw_state.get("compaction_count", 0)),
                "last_compaction_tier": raw_state.get("last_compaction_tier"),
                "grounding_passed": result.grounding_passed,
                "grounding_rewrite_count": int(raw_state.get("grounding_rewrite_count", 0)),
                "judge_status": result.judge_status,
                "judge_findings": list(raw_state.get("judge_findings") or ()),
                "judge_revision_count": int(raw_state.get("judge_revision_count", 0)),
                "has_risk_banner": result.risk_banner is not None,
                "brake_reason": result.brake_reason,
                "proposed_preferences": list(result.proposed_preferences),
            },
            started_at=started_at,
            finished_at=finished_at,
        )
        await self._deps.audit_store.save_trace(record)

    async def _invoke_with_observability(
        self,
        *,
        graph_input: Any,
        session_id: str,
        trace_id: str,
        user_id: str,
        dept_id: str,
        request_text: str,
        initial_mode: str,
        span_name: str,
        emitter: EventEmitter | None = None,
    ) -> AgentTurnResult:
        started_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        config = self._build_config(session_id)
        emitter_token = _ACTIVE_EVENT_EMITTER.set(emitter) if emitter is not None else None
        bind_trace_context(trace_id=trace_id, session_id=session_id, user_id=user_id or None)
        try:
            with trace_span(
                self._tracer,
                span_name,
                attributes={
                    ATTR_DATAPILOT_TRACE_ID: trace_id,
                    ATTR_DATAPILOT_SESSION_ID: session_id,
                    ATTR_DATAPILOT_USER_ID: user_id,
                    ATTR_DATAPILOT_DEPT_ID: dept_id,
                    ATTR_DATAPILOT_MODE: initial_mode,
                },
            ) as span:
                try:
                    raw_output: dict[str, Any] = await self._graph.ainvoke(
                        graph_input, config=config
                    )
                except DataPilotError as exc:
                    if emitter is not None:
                        emitter(
                            AgentEvent(
                                event_type=AgentEventType.ERROR,
                                trace_id=trace_id,
                                session_id=session_id,
                                step=0,
                                payload={"error_code": exc.code, "message": exc.message},
                            )
                        )
                    err_mode: ResolvedMode = "deep" if initial_mode == "deep" else "fast"
                    err_status: TurnStatus = (
                        "refused" if isinstance(exc, FailClosedError) else "error"
                    )
                    err_result = AgentTurnResult(
                        trace_id=trace_id,
                        session_id=session_id,
                        status=err_status,
                        mode=err_mode,
                        answer_text=f"执行失败（{exc.code}）：{exc.message}",
                        error_code=exc.code,
                    )
                    span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, exc.code)
                    await self._persist_audit_trace(
                        result=err_result,
                        raw_state={},
                        working_memory=ProtectedWorkingMemory(),
                        user_id=user_id,
                        dept_id=dept_id,
                        request_text=request_text,
                        started_at=started_at,
                        started_perf=started_perf,
                    )
                    return err_result

                result, wm = _build_turn_result(
                    raw_output,
                    fallback_trace_id=trace_id,
                    fallback_session_id=session_id,
                )
                span.set_attribute(ATTR_DATAPILOT_MODE, result.mode)
                span.set_attribute(
                    ATTR_GEN_AI_USAGE_INPUT_TOKENS, int(raw_output.get("prompt_tokens", 0))
                )
                span.set_attribute(
                    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS, int(raw_output.get("completion_tokens", 0))
                )
                if result.error_code:
                    span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, result.error_code)

                await self._persist_audit_trace(
                    result=result,
                    raw_state=raw_output,
                    working_memory=wm,
                    user_id=user_id,
                    dept_id=dept_id,
                    request_text=request_text,
                    started_at=started_at,
                    started_perf=started_perf,
                )
                return result
        finally:
            clear_trace_context()
            if emitter_token is not None:
                _ACTIVE_EVENT_EMITTER.reset(emitter_token)

    async def _prepare_resume(
        self,
        *,
        session_id: str,
        resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
        trace_id: str | None,
        user_context: UserContext | None = None,
    ) -> tuple[Command[Any], str, str, str, str, str, str]:
        clean_session = session_id.strip()
        if not clean_session:
            raise FailClosedError("INVALID_SESSION_ID", "session_id must be non-empty.")

        config = self._build_config(clean_session)
        snapshot = await self._graph.aget_state(config)
        pending_interrupt = _extract_snapshot_interrupt(snapshot)
        if pending_interrupt is None:
            raise FailClosedError(
                "NO_PENDING_INTERRUPT",
                f"Session '{clean_session}' has no pending interrupt to resume.",
            )

        normalized_payload = _normalize_resume_payload(pending_interrupt, resume_payload)
        values = snapshot.values if isinstance(snapshot.values, Mapping) else {}
        stored_trace_id = str(values.get("trace_id") or "").strip()
        explicit_trace = trace_id.strip() if trace_id and trace_id.strip() else None
        effective_trace_id = explicit_trace or stored_trace_id or uuid.uuid4().hex
        command_update: dict[str, Any] = {}
        if explicit_trace is not None:
            command_update["trace_id"] = effective_trace_id

        if user_context is not None:
            command_update["user_context"] = user_context.model_dump(mode="json")
            wm = ProtectedWorkingMemory.from_state_dict(values.get("working_memory"))
            command_update["working_memory"] = _reintersect_working_memory(
                wm, user_context
            ).to_state_dict()
            user_id = user_context.user_id
            dept_id = user_context.dept_id
        else:
            raw_user_ctx = values.get("user_context")
            user_id = (
                str(raw_user_ctx.get("user_id") or "") if isinstance(raw_user_ctx, Mapping) else ""
            )
            dept_id = (
                str(raw_user_ctx.get("dept_id") or "") if isinstance(raw_user_ctx, Mapping) else ""
            )

        command: Command[Any] = Command(
            resume=normalized_payload,
            update=command_update or None,
        )
        request_text = str(values.get("question") or "")
        resolved_mode = str(values.get("resolved_mode") or "fast")
        return (
            command,
            clean_session,
            effective_trace_id,
            user_id,
            dept_id,
            request_text,
            resolved_mode,
        )

    async def run(
        self,
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AgentTurnResult:
        """Execute one complete (or HITL-paused) turn and return structured AgentTurnResult."""
        effective_trace_id = (
            trace_id.strip() if trace_id is not None and trace_id.strip() else uuid.uuid4().hex
        )
        turn_input = _build_turn_input(request, effective_trace_id)
        return await self._invoke_with_observability(
            graph_input=turn_input,
            session_id=request.session_id,
            trace_id=effective_trace_id,
            user_id=request.user_context.user_id,
            dept_id=request.user_context.dept_id,
            request_text=request.question,
            initial_mode=request.mode,
            span_name="agent.turn",
        )

    async def resume(
        self,
        *,
        session_id: str,
        resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
        trace_id: str | None = None,
        user_context: UserContext | None = None,
    ) -> AgentTurnResult:
        """Resume a paused Deep outline or ask_user interrupt on an existing session thread."""
        (
            command,
            clean_session,
            effective_trace_id,
            user_id,
            dept_id,
            request_text,
            resolved_mode,
        ) = await self._prepare_resume(
            session_id=session_id,
            resume_payload=resume_payload,
            trace_id=trace_id,
            user_context=user_context,
        )
        return await self._invoke_with_observability(
            graph_input=command,
            session_id=clean_session,
            trace_id=effective_trace_id,
            user_id=user_id,
            dept_id=dept_id,
            request_text=request_text,
            initial_mode=resolved_mode,
            span_name="agent.resume",
        )

    async def _stream_execution(
        self,
        *,
        graph_input: Any,
        session_id: str,
        trace_id: str,
        user_id: str,
        dept_id: str,
        request_text: str,
        initial_mode: str,
        span_name: str,
    ) -> AsyncIterator[AgentEvent]:
        queue: asyncio.Queue[AgentEvent | BaseException | None] = asyncio.Queue()

        def _push(event: AgentEvent) -> None:
            queue.put_nowait(event)

        async def _runner() -> None:
            try:
                await self._invoke_with_observability(
                    graph_input=graph_input,
                    session_id=session_id,
                    trace_id=trace_id,
                    user_id=user_id,
                    dept_id=dept_id,
                    request_text=request_text,
                    initial_mode=initial_mode,
                    span_name=span_name,
                    emitter=_push,
                )
            except BaseException as exc:
                queue.put_nowait(exc)
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(_runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def run_stream(
        self,
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Yield real-time AgentEvent objects as nodes execute; FINAL_REPORT arrives post-verify."""
        effective_trace_id = (
            trace_id.strip() if trace_id is not None and trace_id.strip() else uuid.uuid4().hex
        )
        turn_input = _build_turn_input(request, effective_trace_id)
        async for event in self._stream_execution(
            graph_input=turn_input,
            session_id=request.session_id,
            trace_id=effective_trace_id,
            user_id=request.user_context.user_id,
            dept_id=request.user_context.dept_id,
            request_text=request.question,
            initial_mode=request.mode,
            span_name="agent.turn",
        ):
            yield event

    async def resume_stream(
        self,
        *,
        session_id: str,
        resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
        trace_id: str | None = None,
        user_context: UserContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Yield real-time AgentEvent objects while resuming a paused HITL interrupt."""
        (
            command,
            clean_session,
            effective_trace_id,
            user_id,
            dept_id,
            request_text,
            resolved_mode,
        ) = await self._prepare_resume(
            session_id=session_id,
            resume_payload=resume_payload,
            trace_id=trace_id,
            user_context=user_context,
        )
        async for event in self._stream_execution(
            graph_input=command,
            session_id=clean_session,
            trace_id=effective_trace_id,
            user_id=user_id,
            dept_id=dept_id,
            request_text=request_text,
            initial_mode=resolved_mode,
            span_name="agent.resume",
        ):
            yield event


__all__ = [
    "AgentOrchestrator",
    "ModeClassifier",
    "resolve_mode",
]
