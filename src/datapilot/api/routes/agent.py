"""Thin synchronous Agent ask route (strictly 3-layer separated, Fail-Closed defaults)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from datapilot.api.deps import ServicesDep, build_agent_runner, require_admin_auth
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.routes.playground import _normalize_rls_filters
from datapilot.api.schemas import AgentAskRequest, AgentAskResponse, serialize_value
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
) -> ApiResponse[AgentAskResponse]:
    """Execute one Fast Path Agent turn with Fail-Closed RLS and privacy defaults."""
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
