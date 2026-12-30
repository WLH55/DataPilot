"""Thin synchronous Agent ask and read-only session inspection routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from datapilot.api.deps import AgentActorDep, ServicesDep, build_agent_runner, require_admin_auth
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.routes.playground import _normalize_rls_filters
from datapilot.api.schemas import (
    AgentAskRequest,
    AgentAskResponse,
    AgentSessionDetailResponse,
    serialize_value,
)
from datapilot.core.errors import ConfigurationError
from datapilot.data.parquet_store import validate_session_id
from datapilot.semantic.retriever import AccessScope

router = APIRouter(
    prefix="/api/v1/agent",
    tags=["agent"],
    dependencies=[Depends(require_admin_auth)],
)


@router.post("/ask", response_model=ApiResponse[AgentAskResponse])
async def agent_ask(
    body: AgentAskRequest,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[AgentAskResponse]:
    """Execute one Agent turn with Fail-Closed RLS, privacy defaults, and multi-turn PG session."""
    scope = AccessScope(
        allowed_table_refs=(
            frozenset(body.allowed_table_refs) if body.allowed_table_refs is not None else None
        ),
        can_view_masked=body.can_view_masked,
        can_view_confidential=body.can_view_confidential,
        rls_filters=_normalize_rls_filters(body.rls_filters),
        rls_bypass=body.rls_bypass,
    )
    runner = build_agent_runner(services)
    result = await runner.run(
        body.question,
        access_scope=scope,
        domain_code=body.domain_code,
        reference_date=body.reference_date,
        session_id=body.session_id,
        actor=actor,
    )
    return ok(
        AgentAskResponse(
            session_id=result.session_id,
            answer=result.answer,
            model=result.model,
            steps=result.steps,
            grounding_passed=result.grounding_passed,
            grounding_severity=result.grounding_severity,
            grounding_retries=result.grounding_retries,
            grounding_fallback_used=result.grounding_fallback_used,
            brake_triggered=result.brake_triggered,
            data_objects=serialize_value(result.data_objects),
            events=serialize_value(result.events),
            usage={
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.total_tokens,
            },
        )
    )


@router.get("/sessions/{session_id}", response_model=ApiResponse[AgentSessionDetailResponse])
async def get_agent_session(
    session_id: str,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[AgentSessionDetailResponse]:
    """Read-only inspection of one session's metadata, raw turns, and DataObject lineage."""
    validated_sid = validate_session_id(session_id)
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    detail = await services.session_store.get_session_detail(validated_sid, actor=actor)
    return ok(
        AgentSessionDetailResponse(
            session_id=detail.session_id,
            actor=detail.actor,
            domain_code=detail.domain_code,
            status=detail.status,
            version=detail.version,
            access_scope_hash=detail.access_scope_hash,
            visible_table_refs=list(detail.visible_table_refs),
            compression_summary=detail.compression_summary,
            created_at=detail.created_at.isoformat() if detail.created_at else None,
            updated_at=detail.updated_at.isoformat() if detail.updated_at else None,
            turns=serialize_value(detail.turns),
            data_objects=serialize_value(detail.data_objects),
        )
    )
