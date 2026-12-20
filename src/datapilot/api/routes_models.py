"""Super-admin unified 4-role LLM/Embedding config routes with encryption and hot reload."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_runtime,
    require_admin_user,
    require_csrf,
)
from datapilot.api.rbac import UserRecord
from datapilot.db.llm_configs import (
    LlmConfigRepository,
    LlmModelConfigInput,
    LlmRoleConfigSummary,
    LlmRoleSlot,
)
from datapilot.db.tables import semantic_embeddings
from datapilot.llm import LlmSettings, ModelRole

router = APIRouter(
    prefix="/api/v1/admin/models",
    tags=["admin-models"],
    dependencies=[Depends(require_admin_user)],
)


class ModelSlotInputPayload(BaseModel):
    """Editable fields for one model slot (default, reasoning, fast, embed, or judge)."""

    model_config = ConfigDict(extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    model: str | None = Field(default=None, max_length=256)
    timeout_sec: float | None = Field(default=None, gt=0.0, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)


class SaveModelsConfigRequest(BaseModel):
    """Batch save request for default + per-role model overrides."""

    model_config = ConfigDict(extra="forbid")

    slots: list[ModelSlotInputPayload] = Field(min_length=1, max_length=5)


class TestModelRoleRequest(BaseModel):
    """Live probe payload for testing a role using saved or candidate unsaved settings."""

    model_config = ConfigDict(extra="forbid")

    role: ModelRole
    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    model: str | None = Field(default=None, max_length=256)
    timeout_sec: float | None = Field(default=None, gt=0.0, le=120.0)


class EmbedIndexStatusResponse(BaseModel):
    """Snapshot of currently indexed embedding models vs. active embed model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    indexed_models: list[str]
    total_vectors: int
    active_embed_model: str | None = None
    embed_rebuild_recommended: bool = False


class ModelsConfigResponse(BaseModel):
    """Unified response listing masked 5-slot configs and embed rebuild status."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slots: list[LlmRoleConfigSummary]
    embed_index_status: EmbedIndexStatusResponse
    embed_rebuild_recommended: bool = False


class ModelProbeResponse(BaseModel):
    """Connectivity probe outcome for a single model role."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    role: str
    model: str | None = None
    latency_ms: float
    dimensions: int | None = None
    message: str


def _require_model_deps(runtime: WorkbenchRuntime) -> LlmConfigRepository:
    if runtime.llm_config_repo is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MODEL_REPO_NOT_INITIALIZED",
                "message": "模型配置存储未初始化。",
            },
        )
    return runtime.llm_config_repo


async def _compute_embed_index_status(
    runtime: WorkbenchRuntime,
    effective: LlmSettings,
) -> EmbedIndexStatusResponse:
    active_embed = effective.embed_model if effective.is_embed_configured else None
    engine = runtime.store.engine
    if engine is None:
        return EmbedIndexStatusResponse(
            indexed_models=[],
            total_vectors=0,
            active_embed_model=active_embed,
            embed_rebuild_recommended=bool(active_embed),
        )
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(
                    semantic_embeddings.c.model_name,
                    func.count().label("cnt"),
                ).group_by(semantic_embeddings.c.model_name)
            )
        ).all()
    indexed_models = sorted(str(r[0]) for r in rows if r[0])
    total_vectors = sum(int(r[1]) for r in rows)
    rebuild_recommended = bool(active_embed) and (
        total_vectors == 0 or active_embed not in indexed_models
    )
    return EmbedIndexStatusResponse(
        indexed_models=indexed_models,
        total_vectors=total_vectors,
        active_embed_model=active_embed,
        embed_rebuild_recommended=rebuild_recommended,
    )


@router.get("", response_model=ModelsConfigResponse)
async def get_models_config(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelsConfigResponse:
    """Return masked 5-slot model configuration summaries (PG-over-env) and embed index status."""
    repo = _require_model_deps(runtime)
    env_settings = runtime.env_llm_settings or LlmSettings()
    records = await repo.list_records()
    summaries = repo.build_summaries(env_settings, records)
    effective = repo.merge_effective_settings(env_settings, records)
    embed_status = await _compute_embed_index_status(runtime, effective)
    return ModelsConfigResponse(
        slots=summaries,
        embed_index_status=embed_status,
        embed_rebuild_recommended=embed_status.embed_rebuild_recommended,
    )


@router.put(
    "",
    response_model=ModelsConfigResponse,
    dependencies=[Depends(require_csrf)],
)
async def save_models_config(
    body: SaveModelsConfigRequest,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelsConfigResponse:
    """Encrypt API keys, save DB model overrides, and hot-reload LlmRouter without restart."""
    repo = _require_model_deps(runtime)
    env_settings = runtime.env_llm_settings or LlmSettings()
    inputs = [
        LlmModelConfigInput(
            role_key=slot.role_key,
            enabled=slot.enabled,
            base_url=slot.base_url,
            api_key=SecretStr(slot.api_key) if slot.api_key else None,
            clear_api_key=slot.clear_api_key,
            model=slot.model,
            timeout_sec=slot.timeout_sec,
            max_retries=slot.max_retries,
        )
        for slot in body.slots
    ]
    records = await repo.save_slots(inputs, updated_by=admin.id)
    if runtime.runtime_reloader is not None:
        effective = await runtime.runtime_reloader.reload_models()
    else:
        effective = repo.merge_effective_settings(env_settings, records)
        if runtime.llm_router is not None:
            await runtime.llm_router.reload_settings(effective)
    summaries = repo.build_summaries(env_settings, records)
    embed_status = await _compute_embed_index_status(runtime, effective)
    return ModelsConfigResponse(
        slots=summaries,
        embed_index_status=embed_status,
        embed_rebuild_recommended=embed_status.embed_rebuild_recommended,
    )


@router.post(
    "/test",
    response_model=ModelProbeResponse,
    dependencies=[Depends(require_csrf)],
)
async def test_model_role(
    body: TestModelRoleRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelProbeResponse:
    """Run a live connectivity probe for one role using saved or candidate form settings."""
    if runtime.llm_router is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "LLM_ROUTER_UNAVAILABLE", "message": "模型路由器未初始化。"},
        )
    base_settings = runtime.llm_router.settings
    override: LlmSettings | None = None
    if any(v is not None for v in (body.base_url, body.api_key, body.model, body.timeout_sec)):
        role_prefix = body.role.value
        updates: dict[str, object] = {}
        if body.base_url and body.base_url.strip():
            updates[f"{role_prefix}_base_url"] = body.base_url.strip()
        if body.api_key and body.api_key.strip():
            updates[f"{role_prefix}_api_key"] = SecretStr(body.api_key.strip())
        if body.model and body.model.strip():
            updates[f"{role_prefix}_model"] = body.model.strip()
        if body.timeout_sec is not None:
            updates["timeout_sec"] = body.timeout_sec
        override = base_settings.model_copy(update=updates)
    result = await runtime.llm_router.probe_role(body.role, override_settings=override)
    return ModelProbeResponse(**result)


__all__ = [
    "EmbedIndexStatusResponse",
    "ModelProbeResponse",
    "ModelSlotInputPayload",
    "ModelsConfigResponse",
    "SaveModelsConfigRequest",
    "TestModelRoleRequest",
    "router",
]
