"""Typed Pydantic v2 request/response DTOs and serializers for the governance API."""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from datapilot.agent.grounding import GroundingSeverity
from datapilot.core.env import AppEnv
from datapilot.data.adapters.base import DatasourceOptions, WarehouseEngine
from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    CodeStr,
    NonEmptyStr,
    TablePartStr,
)
from datapilot.semantic.proposal_store import ProposalStatus, ProposalType
from datapilot.semantic.store import StoredAsset


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


def serialize_value(obj: Any) -> Any:
    """Recursively convert dataclasses, Pydantic models, enums, and decimals to JSON primitives."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: serialize_value(getattr(obj, f.name)) for f in dataclass_fields(obj) if f.repr
        }
    if isinstance(obj, dict):
        return {str(k): serialize_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [serialize_value(item) for item in obj]
    return str(obj)


def serialize_stored_asset(item: StoredAsset) -> dict[str, Any]:
    """Serialize a StoredAsset consistently for API responses."""
    return {
        "id": item.id,
        "asset_type": item.asset_type.value,
        "asset_key": item.asset_key,
        "domain_code": item.domain_code,
        "table_ref": item.table_ref,
        "content": item.asset.model_dump(mode="json"),
        "status": item.status,
        "updated_by": item.updated_by,
        "updated_at": item.updated_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Datasources, Sync, Watermarks & Drift
# ---------------------------------------------------------------------------


class DatasourceUpsertRequest(_StrictRequest):
    code: CodeStr
    name: NonEmptyStr
    engine: WarehouseEngine
    host: NonEmptyStr
    port: int = Field(ge=1, le=65535)
    database_name: TablePartStr
    username: NonEmptyStr
    password: str | None = Field(default=None, repr=False)
    options: DatasourceOptions = Field(default_factory=DatasourceOptions)


class TableSyncRequest(_StrictRequest):
    database: str | None = None
    tables: list[str] | None = None
    prefixes: list[str] | None = None
    all_tables: bool = False
    preview: bool = True


class WatermarkRefreshRequest(_StrictRequest):
    domain_code: CodeStr | None = None
    table_refs: list[str] | None = None


class DriftPatrolRequest(_StrictRequest):
    datasource_code: CodeStr | None = None
    table_refs: list[str] | None = None


# ---------------------------------------------------------------------------
# Semantic Assets, Joins, Releases, YAML & Embeddings
# ---------------------------------------------------------------------------


class AssetUpsertRequest(_StrictRequest):
    asset_type: AssetType
    payload: dict[str, Any]


class AssetStatusChangeRequest(_StrictRequest):
    asset_type: AssetType
    asset_key: NonEmptyStr


class JoinProbeRequest(_StrictRequest):
    join_key: NonEmptyStr


class RollbackRequest(_StrictRequest):
    version: int = Field(ge=1)


class YamlImportRequest(_StrictRequest):
    yaml_text: NonEmptyStr
    preview: bool = True


class EmbeddingSyncRequest(_StrictRequest):
    domain_code: CodeStr | None = None
    force: bool = False


# ---------------------------------------------------------------------------
# Proposals Inbox
# ---------------------------------------------------------------------------


class ProposalCreateRequest(_StrictRequest):
    domain_code: CodeStr | None = None
    proposal_type: ProposalType
    title: NonEmptyStr
    payload: dict[str, Any]
    source_sql: str | None = None
    rationale: str | None = None


class ProposalApproveRequest(_StrictRequest):
    override_payload: dict[str, Any] | None = None
    review_note: str | None = None


class ProposalRejectRequest(_StrictRequest):
    review_note: str | None = None


# ---------------------------------------------------------------------------
# Playground (Retrieval + Guarded SQL)
# ---------------------------------------------------------------------------


class PlaygroundRetrieveRequest(_StrictRequest):
    query: NonEmptyStr
    domain_code: CodeStr | None = None
    allowed_table_refs: list[str] | None = None
    can_view_masked: bool = True
    can_view_confidential: bool = False


class PlaygroundExpandTableRequest(_StrictRequest):
    domain_code: CodeStr
    table_ref: NonEmptyStr
    can_view_masked: bool = True
    can_view_confidential: bool = False


class PlaygroundJoinPathsRequest(_StrictRequest):
    domain_code: CodeStr
    from_table: NonEmptyStr
    to_table: NonEmptyStr
    max_hops: int = Field(default=5, ge=1, le=5)
    max_paths: int = Field(default=5, ge=1, le=20)
    offset: int = Field(default=0, ge=0)


class PlaygroundSqlRequest(_StrictRequest):
    domain_code: CodeStr
    sql: NonEmptyStr
    datasource_code: CodeStr | None = None
    dialect: Literal["doris", "mysql"] | None = None
    allowed_table_refs: list[str] | None = None
    rls_filters: dict[str, list[str]] = Field(default_factory=dict)
    rls_bypass: bool = False
    can_view_masked: bool = True
    can_view_confidential: bool = False
    max_rows: int = Field(default=100, ge=1, le=500)


# ---------------------------------------------------------------------------
# Agent Ask (Spec A synchronous debug endpoint)
# ---------------------------------------------------------------------------


class AgentAskRequest(_StrictRequest):
    question: NonEmptyStr
    domain_code: CodeStr | None = None
    session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    allowed_table_refs: list[str] | None = None
    rls_filters: dict[str, list[str]] = Field(default_factory=dict)
    rls_bypass: bool = False
    can_view_masked: bool = True
    can_view_confidential: bool = False
    reference_date: date | None = None


class AgentAskResponse(BaseModel):
    session_id: str
    answer: str
    model: str
    steps: int
    grounding_passed: bool
    grounding_severity: GroundingSeverity = "pass"
    grounding_retries: int
    grounding_fallback_used: bool
    brake_triggered: str | None = None
    data_objects: list[dict[str, Any]] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)


class AgentSessionDetailResponse(BaseModel):
    session_id: str
    actor: str
    domain_code: str | None = None
    status: str
    version: int
    access_scope_hash: str | None = None
    visible_table_refs: list[str] = Field(default_factory=list)
    compression_summary: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    turns: list[dict[str, Any]] = Field(default_factory=list)
    data_objects: list[dict[str, Any]] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    env: AppEnv = "dev"
    auth_mode: Literal["token", "dev_anonymous", "unconfigured"]
    patrol_interval_minutes: int


class AssetStatusSummary(BaseModel):
    status: AssetStatus | ProposalStatus
