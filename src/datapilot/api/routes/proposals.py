"""Yellow-lane exploratory calculation proposal inbox routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from datapilot.api.deps import ActorDep, ServicesDep, require_admin_auth
from datapilot.api.responses import ApiResponse, ok
from datapilot.api.schemas import (
    ProposalApproveRequest,
    ProposalCreateRequest,
    ProposalRejectRequest,
    serialize_stored_asset,
    serialize_value,
)
from datapilot.core.errors import NotFoundError
from datapilot.semantic.proposal_store import ProposalInput, ProposalStatus

router = APIRouter(
    prefix="/api/v1/semantic/proposals",
    tags=["proposals"],
    dependencies=[Depends(require_admin_auth)],
)


@router.get("")
async def list_proposals(
    services: ServicesDep,
    domain_code: str | None = None,
    status: ProposalStatus | None = None,
) -> ApiResponse[list[dict[str, Any]]]:
    items = await services.proposal_store.list_proposals(
        domain_code=domain_code,
        status=status,
    )
    return ok([serialize_value(item) for item in items])


@router.get("/{proposal_id}")
async def get_proposal(
    proposal_id: int,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    item = await services.proposal_store.get_proposal(proposal_id)
    if item is None:
        raise NotFoundError(f"提议 #{proposal_id} 不存在")
    return ok(serialize_value(item))


@router.post("", status_code=201)
async def create_proposal(
    body: ProposalCreateRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    stored = await services.proposal_store.create_proposal(
        ProposalInput(
            domain_code=body.domain_code,
            proposal_type=body.proposal_type,
            title=body.title,
            payload=body.payload,
            source_sql=body.source_sql,
            rationale=body.rationale,
        ),
        actor=actor,
    )
    return ok(serialize_value(stored))


@router.post("/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: int,
    body: ProposalApproveRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    proposal, stored_asset = await services.proposal_store.approve_proposal(
        proposal_id,
        actor=actor,
        override_payload=body.override_payload,
        review_note=body.review_note,
    )
    return ok(
        {
            "proposal": serialize_value(proposal),
            "asset": serialize_stored_asset(stored_asset),
        }
    )


@router.post("/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: int,
    body: ProposalRejectRequest,
    actor: ActorDep,
    services: ServicesDep,
) -> ApiResponse[dict[str, Any]]:
    proposal = await services.proposal_store.reject_proposal(
        proposal_id,
        actor=actor,
        review_note=body.review_note,
    )
    return ok(serialize_value(proposal))
