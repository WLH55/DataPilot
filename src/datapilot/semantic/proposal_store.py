"""PostgreSQL staging store for exploratory semantic-layer asset proposals."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import NotFoundError
from datapilot.db.tables import semantic_assets, semantic_proposals
from datapilot.semantic.assets import (
    AssetType,
    CodeStr,
    NonEmptyStr,
    compute_asset_key,
    ensure_asset_code,
    extract_scope_columns,
    validate_asset,
)
from datapilot.semantic.errors import ProposalConflictError
from datapilot.semantic.store import StoredAsset, _require_actor, _row_to_stored_asset

ProposalType = Literal["metric", "join", "rule", "verified_query"]
ProposalStatus = Literal["pending", "approved", "rejected"]

_PROPOSAL_TO_ASSET_TYPE: dict[ProposalType, AssetType] = {
    "metric": AssetType.METRIC,
    "join": AssetType.JOIN,
    "rule": AssetType.RULE,
    "verified_query": AssetType.VERIFIED_QUERY,
}


class ProposalInput(BaseModel):
    """Input payload for creating an exploratory semantic proposal."""

    model_config = ConfigDict(extra="forbid")

    domain_code: CodeStr | None = None
    proposal_type: ProposalType
    title: NonEmptyStr
    payload: dict[str, Any]
    source_sql: str | None = None
    rationale: str | None = None


@dataclass(frozen=True, slots=True)
class StoredProposal:
    """Persisted proposal record from semantic_proposals."""

    id: int
    domain_code: str | None
    proposal_type: ProposalType
    title: str
    payload: dict[str, Any]
    source_sql: str | None
    rationale: str | None
    status: ProposalStatus
    proposed_by: str
    reviewed_by: str | None
    review_note: str | None
    applied_asset_key: str | None
    created_at: datetime
    reviewed_at: datetime | None


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _row_to_stored_proposal(row: RowMapping) -> StoredProposal:
    return StoredProposal(
        id=int(row["id"]),
        domain_code=row["domain_code"],
        proposal_type=cast(ProposalType, row["proposal_type"]),
        title=str(row["title"]),
        payload=dict(row["payload"]) if isinstance(row["payload"], Mapping) else {},
        source_sql=row["source_sql"],
        rationale=row["rationale"],
        status=cast(ProposalStatus, row["status"]),
        proposed_by=str(row["proposed_by"]),
        reviewed_by=row["reviewed_by"],
        review_note=row["review_note"],
        applied_asset_key=row["applied_asset_key"],
        created_at=row["created_at"],
        reviewed_at=row["reviewed_at"],
    )


class SemanticProposalStore:
    """Async PostgreSQL repository for staging and approving exploratory proposals."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_proposal(
        self,
        data: ProposalInput | Mapping[str, Any],
        *,
        actor: str,
    ) -> StoredProposal:
        """Stage a yellow-lane exploratory proposal without touching semantic_assets."""
        cleaned_actor = _require_actor(actor)
        item = data if isinstance(data, ProposalInput) else ProposalInput.model_validate(data)
        stmt = (
            insert(semantic_proposals)
            .values(
                domain_code=item.domain_code,
                proposal_type=item.proposal_type,
                title=item.title,
                payload=dict(item.payload),
                source_sql=_clean_optional_text(item.source_sql),
                rationale=_clean_optional_text(item.rationale),
                status="pending",
                proposed_by=cleaned_actor,
                created_at=func.now(),
            )
            .returning(semantic_proposals)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_stored_proposal(row)

    async def get_proposal(self, proposal_id: int) -> StoredProposal | None:
        """Fetch a single proposal by ID."""
        stmt = select(semantic_proposals).where(semantic_proposals.c.id == proposal_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().first()
        return _row_to_stored_proposal(row) if row is not None else None

    async def list_proposals(
        self,
        *,
        domain_code: str | None = None,
        status: ProposalStatus | None = None,
    ) -> list[StoredProposal]:
        """List proposals newest-first with optional domain and status filters."""
        stmt: Select[Any] = select(semantic_proposals)
        if domain_code is not None:
            stmt = stmt.where(semantic_proposals.c.domain_code == domain_code)
        if status is not None:
            stmt = stmt.where(semantic_proposals.c.status == status)
        stmt = stmt.order_by(semantic_proposals.c.created_at.desc(), semantic_proposals.c.id.desc())
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_stored_proposal(row) for row in rows]

    async def approve_proposal(
        self,
        proposal_id: int,
        *,
        actor: str,
        override_payload: Mapping[str, Any] | None = None,
        review_note: str | None = None,
    ) -> tuple[StoredProposal, StoredAsset]:
        """Atomically approve a pending proposal and upsert the validated asset into editing."""
        cleaned_actor = _require_actor(actor)
        cleaned_note = _clean_optional_text(review_note)

        async with self._engine.begin() as conn:
            locked = (
                (
                    await conn.execute(
                        select(semantic_proposals)
                        .where(semantic_proposals.c.id == proposal_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if locked is None:
                raise NotFoundError(f"提议 #{proposal_id} 不存在")
            if locked["status"] != "pending":
                raise ProposalConflictError(
                    f"提议 #{proposal_id} 当前状态为 '{locked['status']}'，无法重复审核"
                )

            proposal_type = cast(ProposalType, locked["proposal_type"])
            target_asset_type = _PROPOSAL_TO_ASSET_TYPE[proposal_type]
            raw_payload = dict(
                override_payload if override_payload is not None else locked["payload"]
            )
            locked_domain = locked["domain_code"]
            if locked_domain is not None:
                if proposal_type in {"metric", "rule", "verified_query"}:
                    payload_domain = raw_payload.get("domain_code")
                    if payload_domain and payload_domain != locked_domain:
                        raise ValueError(
                            f"提议资产的 domain_code ({payload_domain!r}) 与所属模块 "
                            f"({locked_domain!r}) 不一致"
                        )
                    raw_payload["domain_code"] = locked_domain
                elif proposal_type == "join":
                    payload_scope = raw_payload.get("scope")
                    if payload_scope is None or payload_scope == "":
                        raw_payload["scope"] = locked_domain
                    elif payload_scope != locked_domain:
                        raise ValueError(
                            f"提议关联边的 scope ({payload_scope!r}) 与所属模块 "
                            f"({locked_domain!r}) 不一致"
                        )

            prepared_payload = ensure_asset_code(target_asset_type, raw_payload)
            asset = validate_asset(target_asset_type, prepared_payload, ignore_extra=False)
            asset_key = compute_asset_key(asset)
            domain_code, table_ref = extract_scope_columns(asset)
            content = asset.model_dump(mode="json")

            asset_stmt = (
                pg_insert(semantic_assets)
                .values(
                    asset_type=target_asset_type.value,
                    asset_key=asset_key,
                    domain_code=domain_code,
                    table_ref=table_ref,
                    content=content,
                    status="active",
                    updated_by=cleaned_actor,
                    updated_at=func.now(),
                )
                .on_conflict_do_update(
                    index_elements=["asset_type", "asset_key"],
                    set_={
                        "domain_code": domain_code,
                        "table_ref": table_ref,
                        "content": content,
                        "updated_by": cleaned_actor,
                        "updated_at": func.now(),
                    },
                )
                .returning(semantic_assets)
            )
            asset_row = (await conn.execute(asset_stmt)).mappings().one()

            proposal_stmt = (
                update(semantic_proposals)
                .where(
                    semantic_proposals.c.id == proposal_id,
                    semantic_proposals.c.status == "pending",
                )
                .values(
                    domain_code=domain_code or locked["domain_code"],
                    payload=content,
                    status="approved",
                    reviewed_by=cleaned_actor,
                    review_note=cleaned_note,
                    applied_asset_key=asset_key,
                    reviewed_at=func.now(),
                )
                .returning(semantic_proposals)
            )
            updated_row = (await conn.execute(proposal_stmt)).mappings().first()
            if updated_row is None:
                raise ProposalConflictError(f"提议 #{proposal_id} 已被其他审核人处理")

        return _row_to_stored_proposal(updated_row), _row_to_stored_asset(asset_row)

    async def reject_proposal(
        self,
        proposal_id: int,
        *,
        actor: str,
        review_note: str | None = None,
    ) -> StoredProposal:
        """Atomically reject a pending proposal without modifying semantic_assets."""
        cleaned_actor = _require_actor(actor)
        cleaned_note = _clean_optional_text(review_note)

        async with self._engine.begin() as conn:
            locked = (
                (
                    await conn.execute(
                        select(semantic_proposals)
                        .where(semantic_proposals.c.id == proposal_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if locked is None:
                raise NotFoundError(f"提议 #{proposal_id} 不存在")
            if locked["status"] != "pending":
                raise ProposalConflictError(
                    f"提议 #{proposal_id} 当前状态为 '{locked['status']}'，无法重复审核"
                )
            updated_row = (
                (
                    await conn.execute(
                        update(semantic_proposals)
                        .where(
                            semantic_proposals.c.id == proposal_id,
                            semantic_proposals.c.status == "pending",
                        )
                        .values(
                            status="rejected",
                            reviewed_by=cleaned_actor,
                            review_note=cleaned_note,
                            reviewed_at=func.now(),
                        )
                        .returning(semantic_proposals)
                    )
                )
                .mappings()
                .one()
            )
        return _row_to_stored_proposal(updated_row)
