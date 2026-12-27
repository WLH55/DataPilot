"""Unit tests for SemanticProposalStore staging and atomic approval workflow."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import NotFoundError
from datapilot.semantic.assets import AssetType
from datapilot.semantic.errors import ProposalConflictError
from datapilot.semantic.proposal_store import ProposalInput, SemanticProposalStore
from datapilot.semantic.store import SemanticAssetStore


async def test_proposal_create_approve_and_conflict(pg_engine: AsyncEngine) -> None:
    asset_store = SemanticAssetStore(pg_engine)
    prop_store = SemanticProposalStore(pg_engine)

    created = await prop_store.create_proposal(
        ProposalInput(
            domain_code="realtime",
            proposal_type="metric",
            title="千次展示成本 CPM",
            payload={
                "kind": "single",
                "name": "千次展示成本",
                "additivity": "non_additive",
                "unit": "USD",
                "routes": [
                    {
                        "table_ref": "doris_main:tianji_bi.ads_daily",
                        "expression": (
                            "SUM(cost_micros) / 1000000.0 / NULLIF(SUM(impressions), 0) * 1000"
                        ),
                    }
                ],
            },
            source_sql="SELECT stat_date, SUM(cost_micros)/1000000.0 AS cpm FROM ads_daily",
            rationale="运营分析高频指标，申请转正",
        ),
        actor="analyst_li",
    )
    assert created.status == "pending"
    assert created.proposed_by == "analyst_li"
    assert created.applied_asset_key is None
    assert await asset_store.list_assets(AssetType.METRIC) == []

    pending_list = await prop_store.list_proposals(domain_code="realtime", status="pending")
    assert [p.id for p in pending_list] == [created.id]

    approved, stored_asset = await prop_store.approve_proposal(
        created.id,
        actor="admin_wang",
        review_note="公式核验无误，采纳进入编辑区",
    )
    assert approved.status == "approved"
    assert approved.reviewed_by == "admin_wang"
    assert approved.review_note == "公式核验无误，采纳进入编辑区"
    assert approved.applied_asset_key == stored_asset.asset_key
    assert stored_asset.asset_type is AssetType.METRIC
    assert stored_asset.asset_key.startswith("realtime|metric_")
    assert stored_asset.updated_by == "admin_wang"

    # Re-approving or rejecting an already approved proposal must fail with ProposalConflictError.
    with pytest.raises(ProposalConflictError):
        await prop_store.approve_proposal(created.id, actor="admin_wang")
    with pytest.raises(ProposalConflictError):
        await prop_store.reject_proposal(created.id, actor="admin_wang")


async def test_proposal_invalid_approve_rolls_back_and_reject_works(
    pg_engine: AsyncEngine,
) -> None:
    prop_store = SemanticProposalStore(pg_engine)
    created = await prop_store.create_proposal(
        ProposalInput(
            domain_code="realtime",
            proposal_type="rule",
            title="残缺规则草稿",
            payload={"name": "自然量"},  # missing required description
        ),
        actor="analyst_li",
    )

    with pytest.raises(ValidationError):
        await prop_store.approve_proposal(created.id, actor="admin_wang")

    still_pending = await prop_store.get_proposal(created.id)
    assert still_pending is not None
    assert still_pending.status == "pending"

    rejected = await prop_store.reject_proposal(
        created.id,
        actor="admin_wang",
        review_note="口径尚不明确，暂不采纳",
    )
    assert rejected.status == "rejected"
    assert rejected.reviewed_by == "admin_wang"
    assert rejected.applied_asset_key is None

    with pytest.raises(ProposalConflictError):
        await prop_store.reject_proposal(created.id, actor="admin_wang")
    with pytest.raises(NotFoundError):
        await prop_store.approve_proposal(999999, actor="admin_wang")


async def test_proposal_approve_blocks_cross_domain_spoof_and_join_scope_escalation(
    pg_engine: AsyncEngine,
) -> None:
    prop_store = SemanticProposalStore(pg_engine)
    spoof = await prop_store.create_proposal(
        ProposalInput(
            domain_code="marketing",
            proposal_type="rule",
            title="跨模块篡改尝试",
            payload={
                "domain_code": "finance",
                "name": "非法跨模块规则",
                "description": "attempt",
            },
        ),
        actor="user_a",
    )
    with pytest.raises(ValueError, match="不一致"):
        await prop_store.approve_proposal(spoof.id, actor="admin")

    join_prop = await prop_store.create_proposal(
        ProposalInput(
            domain_code="marketing",
            proposal_type="join",
            title="未填 scope 的关联边",
            payload={
                "left_table_ref": "ds:db.a",
                "right_table_ref": "ds:db.b",
                "on": [{"left_column": "id", "right_column": "id"}],
                "cardinality": "many_to_one",
            },
        ),
        actor="user_a",
    )
    approved, stored_join = await prop_store.approve_proposal(join_prop.id, actor="admin")
    assert approved.status == "approved"
    assert stored_join.domain_code == "marketing"
    assert stored_join.asset_key.startswith("marketing|")
