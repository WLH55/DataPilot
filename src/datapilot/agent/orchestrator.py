"""High-level AgentOrchestrator facade for turn execution, SSE streaming, and audit."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from opentelemetry import trace
from opentelemetry.trace import Tracer

from datapilot.agent.graph import (
    _ACTIVE_EVENT_EMITTER,
    EventEmitter,
    PostAnswerHook,
    build_agent_graph,
)
from datapilot.agent.prompt import PromptComposer
from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentGraphState,
    AgentTurnRequest,
    AgentTurnResult,
    ChartBlockPayload,
    ProtectedWorkingMemory,
    SqlExecutionEventPayload,
    ToolRuntimeDeps,
    TurnStatus,
)
from datapilot.agent.tools import AgentToolExecutor
from datapilot.core.errors import DataPilotError, FailClosedError
from datapilot.core.policy import DEFAULT_POLICY, HarnessPolicy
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
    PostgresSpanExporter,
    trace_span,
)


def _build_turn_input(request: AgentTurnRequest, trace_id: str) -> AgentGraphState:
    messages = [dict(msg) for msg in request.history]
    messages.append({"role": "user", "content": request.question})
    return {
        "trace_id": trace_id,
        "session_id": request.session_id,
        "question": request.question,
        "user_context": request.user_context.model_dump(mode="json"),
        "max_context_tokens": request.max_context_tokens,
        "messages": messages,
        "working_memory": ProtectedWorkingMemory().to_state_dict(),
        "step_count": 0,
        "sql_retry_count": 0,
        "last_call_signature": None,
        "consecutive_repeat_count": 0,
        "brake_reason": None,
        "charts": [],
        "sql_logs": [],
        "events": [],
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "answer_text": "",
        "grounding_passed": False,
        "grounding_rewrite_count": 0,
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
    wm = ProtectedWorkingMemory.from_state_dict(raw_output.get("working_memory"))
    charts = tuple(
        ChartBlockPayload.model_validate(item) for item in raw_output.get("charts") or ()
    )
    sql_logs = tuple(
        SqlExecutionEventPayload.model_validate(item) for item in raw_output.get("sql_logs") or ()
    )
    prompt_tokens = int(raw_output.get("prompt_tokens", 0))
    completion_tokens = int(raw_output.get("completion_tokens", 0))
    total_tokens = int(raw_output.get("total_tokens", 0)) or (prompt_tokens + completion_tokens)
    result = AgentTurnResult(
        trace_id=str(raw_output.get("trace_id") or fallback_trace_id),
        session_id=str(raw_output.get("session_id") or fallback_session_id),
        status=raw_output.get("status", "ok"),
        answer_text=str(raw_output.get("answer_text") or ""),
        charts=charts,
        sql_logs=sql_logs,
        grounding_passed=bool(raw_output.get("grounding_passed", False)),
        active_obj_ids=tuple(obj.obj_id for obj in wm.data_objects),
        data_objects=wm.data_objects,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        error_code=raw_output.get("error_code"),
        brake_reason=raw_output.get("brake_reason"),
    )
    return result, wm


class AgentOrchestrator:
    """Facade wrapping the 2-node LangGraph StateGraph with streaming, tracing, and audit."""

    def __init__(
        self,
        deps: ToolRuntimeDeps,
        *,
        policy: HarnessPolicy = DEFAULT_POLICY,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        prompt_composer: PromptComposer | None = None,
        tool_executor: AgentToolExecutor | None = None,
        post_answer_hook: PostAnswerHook | None = None,
        tracer: Tracer | None = None,
        span_exporter: PostgresSpanExporter | None = None,
    ) -> None:
        self._deps = deps
        self._policy = policy
        self._checkpointer = checkpointer
        self._tracer: Tracer = tracer if tracer is not None else trace.get_tracer("datapilot.agent")
        self._span_exporter = span_exporter
        self._graph: CompiledStateGraph[Any, Any, Any, Any] = build_agent_graph(
            deps,
            policy=policy,
            checkpointer=checkpointer,
            prompt_composer=prompt_composer,
            tool_executor=tool_executor,
            post_answer_hook=post_answer_hook,
            tracer=self._tracer,
        )

    @property
    def graph(self) -> CompiledStateGraph[Any, Any, Any, Any]:
        """Expose compiled LangGraph instance for inspection or testing."""
        return self._graph

    @property
    def checkpointer(self) -> BaseCheckpointSaver[Any] | None:
        """Expose optional checkpointer bound to this orchestrator (None by default)."""
        return self._checkpointer

    def _build_config(self, session_id: str) -> Any:
        config: dict[str, Any] = {"recursion_limit": max(100, self._policy.max_steps * 4)}
        if self._checkpointer is not None:
            config["configurable"] = {"thread_id": session_id}
        return config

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
        spans_json: list[dict[str, Any]] = (
            [item.to_dict() for item in self._span_exporter.drain_spans(trace_id=result.trace_id)]
            if self._span_exporter is not None
            else []
        )
        record = AuditTraceRecord(
            trace_id=result.trace_id,
            session_id=result.session_id,
            user_id=user_id,
            dept_id=dept_id,
            request_text=request_text,
            mode="standard",
            status=result.status,
            error_code=result.error_code,
            total_tokens=result.total_tokens,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            latency_ms=latency_ms,
            spans_json=spans_json,
            metadata_json={
                "retrieved_tables": [tbl.table_fqn for tbl in working_memory.tables],
                "retrieved_metrics": [metric.name for metric in working_memory.metrics],
                "active_obj_ids": list(result.active_obj_ids),
                "charts_count": len(result.charts),
                "sql_count": len(result.sql_logs),
                "step_count": int(raw_state.get("step_count", 0)),
                "grounding_passed": result.grounding_passed,
                "grounding_rewrite_count": int(raw_state.get("grounding_rewrite_count", 0)),
                "brake_reason": result.brake_reason,
            },
            started_at=started_at,
            finished_at=finished_at,
        )
        await self._deps.audit_store.save_trace(record)

    async def _invoke_with_observability(
        self,
        *,
        request: AgentTurnRequest,
        trace_id: str,
        emitter: EventEmitter | None = None,
    ) -> AgentTurnResult:
        started_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        session_id = request.session_id
        user_id = request.user_context.user_id
        dept_id = request.user_context.dept_id
        turn_input = _build_turn_input(request, trace_id)
        config = self._build_config(session_id)
        emitter_token = _ACTIVE_EVENT_EMITTER.set(emitter) if emitter is not None else None
        bind_trace_context(trace_id=trace_id, session_id=session_id, user_id=user_id or None)
        caught_error: DataPilotError | None = None
        unexpected_exc: Exception | None = None
        raw_output: dict[str, Any] = {}
        result: AgentTurnResult | None = None
        wm: ProtectedWorkingMemory = ProtectedWorkingMemory()
        persisted = False
        try:
            with trace_span(
                self._tracer,
                "agent.turn",
                attributes={
                    ATTR_DATAPILOT_TRACE_ID: trace_id,
                    ATTR_DATAPILOT_SESSION_ID: session_id,
                    ATTR_DATAPILOT_USER_ID: user_id,
                    ATTR_DATAPILOT_DEPT_ID: dept_id,
                    ATTR_DATAPILOT_MODE: "standard",
                },
            ) as span:
                try:
                    raw_output = await self._graph.ainvoke(turn_input, config=config)
                except DataPilotError as exc:
                    caught_error = exc
                    span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, exc.code)
                except Exception as exc:
                    unexpected_exc = exc
                    span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, type(exc).__name__)
                else:
                    result, wm = _build_turn_result(
                        raw_output,
                        fallback_trace_id=trace_id,
                        fallback_session_id=session_id,
                    )
                    span.set_attribute(ATTR_GEN_AI_USAGE_INPUT_TOKENS, result.prompt_tokens)
                    span.set_attribute(ATTR_GEN_AI_USAGE_OUTPUT_TOKENS, result.completion_tokens)
                    if result.error_code:
                        span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, result.error_code)

            # Persist AFTER agent.turn span exits so SimpleSpanProcessor has exported it.
            if unexpected_exc is not None:
                err_code = type(unexpected_exc).__name__
                err_result = AgentTurnResult(
                    trace_id=trace_id,
                    session_id=session_id,
                    status="error",
                    answer_text=f"执行失败（{err_code}）：{unexpected_exc}",
                    error_code=err_code,
                )
                persisted = True
                await self._persist_audit_trace(
                    result=err_result,
                    raw_state=raw_output,
                    working_memory=wm,
                    user_id=user_id,
                    dept_id=dept_id,
                    request_text=request.question,
                    started_at=started_at,
                    started_perf=started_perf,
                )
                raise unexpected_exc

            if caught_error is not None:
                err_status: TurnStatus = (
                    "refused" if isinstance(caught_error, FailClosedError) else "error"
                )
                err_result = AgentTurnResult(
                    trace_id=trace_id,
                    session_id=session_id,
                    status=err_status,
                    answer_text=f"执行失败（{caught_error.code}）：{caught_error.message}",
                    error_code=caught_error.code,
                )
                persisted = True
                await self._persist_audit_trace(
                    result=err_result,
                    raw_state={},
                    working_memory=ProtectedWorkingMemory(),
                    user_id=user_id,
                    dept_id=dept_id,
                    request_text=request.question,
                    started_at=started_at,
                    started_perf=started_perf,
                )
                if emitter is not None:
                    emitter(
                        AgentEvent(
                            event_type=AgentEventType.ERROR,
                            trace_id=trace_id,
                            session_id=session_id,
                            step=0,
                            payload={
                                "error_code": caught_error.code,
                                "message": caught_error.message,
                            },
                            result=err_result,
                        )
                    )
                return err_result

            assert result is not None
            persisted = True
            await self._persist_audit_trace(
                result=result,
                raw_state=raw_output,
                working_memory=wm,
                user_id=user_id,
                dept_id=dept_id,
                request_text=request.question,
                started_at=started_at,
                started_perf=started_perf,
            )
            if emitter is not None:
                emitter(
                    AgentEvent(
                        event_type=AgentEventType.FINAL_REPORT,
                        trace_id=trace_id,
                        session_id=session_id,
                        step=int(raw_output.get("step_count", 0)),
                        payload={
                            "status": result.status,
                            "answer_text": result.answer_text,
                            "grounding_passed": result.grounding_passed,
                            "error_code": result.error_code,
                            "brake_reason": result.brake_reason,
                            "charts_count": len(result.charts),
                        },
                        result=result,
                    )
                )
            return result
        finally:
            if not persisted and self._span_exporter is not None:
                # Drain orphaned spans (e.g. CancelledError) to prevent buffer memory leaks.
                self._span_exporter.drain_spans(trace_id=trace_id)
            clear_trace_context()
            if emitter_token is not None:
                _ACTIVE_EVENT_EMITTER.reset(emitter_token)

    async def run(
        self,
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AgentTurnResult:
        """Execute one turn and return structured AgentTurnResult."""
        effective_trace_id = (
            trace_id.strip() if trace_id is not None and trace_id.strip() else uuid.uuid4().hex
        )
        return await self._invoke_with_observability(
            request=request,
            trace_id=effective_trace_id,
        )

    async def run_stream(
        self,
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Yield real-time AgentEvents; the terminal event carries ``event.result``."""
        effective_trace_id = (
            trace_id.strip() if trace_id is not None and trace_id.strip() else uuid.uuid4().hex
        )
        queue: asyncio.Queue[AgentEvent | BaseException | None] = asyncio.Queue()

        def _push(event: AgentEvent) -> None:
            queue.put_nowait(event)

        async def _runner() -> None:
            try:
                await self._invoke_with_observability(
                    request=request,
                    trace_id=effective_trace_id,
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


__all__ = ["AgentOrchestrator"]
