"""Super-admin reusable model profile registry and 4-role binding routes with hot reload."""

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
from datapilot.core.errors import RecoverableToolError
from datapilot.db.llm_configs import (
    LlmConfigRepository,
    LlmModelConfigInput,
    LlmModelProfileInput,
    LlmModelProfileSummary,
    LlmRoleConfigSummary,
    LlmRoleSlot,
    ModelProfileType,
)
from datapilot.db.tables import semantic_embeddings
from datapilot.llm import LlmSettings, ModelRole

router = APIRouter(
    prefix="/api/v1/admin/models",
    tags=["admin-models"],
    dependencies=[Depends(require_admin_user)],
)


class ModelProfileUpsertPayload(BaseModel):
    """Create or update payload for a reusable chat/embedding model profile."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    model_type: ModelProfileType = "chat"
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    model: str = Field(min_length=1, max_length=256)
    timeout_sec: float | None = Field(default=None, gt=0.0, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    description: str = Field(default="", max_length=500)


class ModelSlotInputPayload(BaseModel):
    """Editable binding/override fields for one role slot (default/reasoning/fast/embed/judge)."""

    model_config = ConfigDict(extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
    profile_id: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    model: str | None = Field(default=None, max_length=256)
    timeout_sec: float | None = Field(default=None, gt=0.0, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)


class SaveModelsConfigRequest(BaseModel):
    """Batch save request for default + per-role model profile bindings or legacy overrides."""

    model_config = ConfigDict(extra="forbid")

    slots: list[ModelSlotInputPayload] = Field(min_length=1, max_length=5)


class TestModelRoleRequest(BaseModel):
    """Live probe payload for testing a role using saved, profile_id, or unsaved settings."""

    model_config = ConfigDict(extra="forbid")

    role: ModelRole
    profile_id: str | None = Field(default=None, max_length=128)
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
    """Unified response listing reusable profiles, 5-slot bindings, and embed rebuild status."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profiles: list[LlmModelProfileSummary] = Field(default_factory=list)
    slots: list[LlmRoleConfigSummary]
    embed_index_status: EmbedIndexStatusResponse
    embed_rebuild_recommended: bool = False


class ModelProbeResponse(BaseModel):
    """Connectivity probe outcome for a single model role or profile."""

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


async def _build_config_response(
    runtime: WorkbenchRuntime,
    repo: LlmConfigRepository,
    env_settings: LlmSettings,
) -> ModelsConfigResponse:
    records = await repo.list_records()
    profiles = await repo.list_profiles()
    profile_summaries = repo.build_profile_summaries(profiles, records)
    summaries = repo.build_summaries(env_settings, records, profiles)
    effective = repo.merge_effective_settings(env_settings, records, profiles)
    embed_status = await _compute_embed_index_status(runtime, effective)
    return ModelsConfigResponse(
        profiles=profile_summaries,
        slots=summaries,
        embed_index_status=embed_status,
        embed_rebuild_recommended=embed_status.embed_rebuild_recommended,
    )


async def _reload_router(
    runtime: WorkbenchRuntime,
    repo: LlmConfigRepository,
    env_settings: LlmSettings,
) -> LlmSettings:
    if runtime.runtime_reloader is not None:
        return await runtime.runtime_reloader.reload_models()
    records = await repo.list_records()
    profiles = await repo.list_profiles()
    effective = repo.merge_effective_settings(env_settings, records, profiles)
    if runtime.llm_router is not None:
        await runtime.llm_router.reload_settings(effective)
    return effective


def _to_profile_input(body: ModelProfileUpsertPayload) -> LlmModelProfileInput:
    return LlmModelProfileInput(
        name=body.name,
        model_type=body.model_type,
        base_url=body.base_url,
        api_key=SecretStr(body.api_key) if body.api_key else None,
        clear_api_key=body.clear_api_key,
        model=body.model,
        timeout_sec=body.timeout_sec,
        max_retries=body.max_retries,
        description=body.description,
    )


def _build_override_for_profile(
    base_settings: LlmSettings,
    role: ModelRole,
    base_url: str,
    api_key: SecretStr | None,
    model: str,
    timeout_sec: float | None,
) -> LlmSettings:
    role_prefix = role.value
    updates: dict[str, object] = {
        f"{role_prefix}_base_url": base_url.strip(),
        f"{role_prefix}_model": model.strip(),
    }
    if api_key is not None:
        updates[f"{role_prefix}_api_key"] = api_key
    if timeout_sec is not None:
        updates["timeout_sec"] = timeout_sec
    return base_settings.model_copy(update=updates)


@router.get("", response_model=ModelsConfigResponse)
async def get_models_config(
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelsConfigResponse:
    """Return reusable model profiles, masked 5-slot bindings, and embed index status."""
    repo = _require_model_deps(runtime)
    env_settings = runtime.env_llm_settings or LlmSettings()
    return await _build_config_response(runtime, repo, env_settings)


@router.post(
    "/profiles",
    response_model=LlmModelProfileSummary,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_model_profile(
    body: ModelProfileUpsertPayload,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> LlmModelProfileSummary:
    """Create a reusable encrypted model profile in the model pool."""
    repo = _require_model_deps(runtime)
    created = await repo.create_profile(_to_profile_input(body), actor_id=admin.id)
    records = await repo.list_records()
    return repo.build_profile_summaries({created.id: created}, records)[0]


@router.put(
    "/profiles/{profile_id}",
    response_model=LlmModelProfileSummary,
    dependencies=[Depends(require_csrf)],
)
async def update_model_profile(
    profile_id: str,
    body: ModelProfileUpsertPayload,
    admin: Annotated[UserRecord, Depends(require_admin_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> LlmModelProfileSummary:
    """Update a model profile and hot-reload LlmRouter if bound to any active role."""
    repo = _require_model_deps(runtime)
    env_settings = runtime.env_llm_settings or LlmSettings()
    updated = await repo.update_profile(profile_id, _to_profile_input(body), actor_id=admin.id)
    records = await repo.list_records()
    summary = repo.build_profile_summaries({updated.id: updated}, records)[0]
    if summary.bound_roles:
        await _reload_router(runtime, repo, env_settings)
    return summary


@router.delete(
    "/profiles/{profile_id}",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_csrf)],
)
async def delete_model_profile(
    profile_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> dict[str, str]:
    """Delete an unbound model profile; raises 409 MODEL_PROFILE_IN_USE if referenced."""
    repo = _require_model_deps(runtime)
    deleted = await repo.delete_profile(profile_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "MODEL_PROFILE_NOT_FOUND",
                "message": f"模型配置 '{profile_id}' 不存在。",
            },
        )
    return {"status": "ok"}


@router.post(
    "/profiles/{profile_id}/test",
    response_model=ModelProbeResponse,
    dependencies=[Depends(require_csrf)],
)
async def test_model_profile(
    profile_id: str,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelProbeResponse:
    """Run a live connectivity probe directly against a persisted model profile."""
    repo = _require_model_deps(runtime)
    if runtime.llm_router is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "LLM_ROUTER_UNAVAILABLE", "message": "模型路由器未初始化。"},
        )
    prof = await repo.get_profile(profile_id)
    if prof is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "MODEL_PROFILE_NOT_FOUND",
                "message": f"模型配置 '{profile_id}' 不存在。",
            },
        )
    role = ModelRole.EMBED if prof.model_type == "embedding" else ModelRole.REASONING
    api_key: SecretStr | None = None
    if prof.encrypted_api_key and runtime.cipher is not None:
        api_key = SecretStr(runtime.cipher.decrypt(prof.encrypted_api_key))
    override = _build_override_for_profile(
        runtime.llm_router.settings,
        role,
        prof.base_url,
        api_key,
        prof.model,
        prof.timeout_sec,
    )
    result = await runtime.llm_router.probe_role(role, override_settings=override)
    return ModelProbeResponse(**result)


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
    """Save role-to-profile bindings (or legacy inline overrides) and hot-reload LlmRouter."""
    repo = _require_model_deps(runtime)
    env_settings = runtime.env_llm_settings or LlmSettings()
    inputs = [
        LlmModelConfigInput(
            role_key=slot.role_key,
            enabled=slot.enabled,
            profile_id=slot.profile_id,
            base_url=slot.base_url,
            api_key=SecretStr(slot.api_key) if slot.api_key else None,
            clear_api_key=slot.clear_api_key,
            model=slot.model,
            timeout_sec=slot.timeout_sec,
            max_retries=slot.max_retries,
        )
        for slot in body.slots
    ]
    await repo.save_slots(inputs, updated_by=admin.id)
    await _reload_router(runtime, repo, env_settings)
    return await _build_config_response(runtime, repo, env_settings)


@router.post(
    "/test",
    response_model=ModelProbeResponse,
    dependencies=[Depends(require_csrf)],
)
async def test_model_role(
    body: TestModelRoleRequest,
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ModelProbeResponse:
    """Run a live connectivity probe for a role using saved, profile_id, or candidate settings."""
    if runtime.llm_router is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "LLM_ROUTER_UNAVAILABLE", "message": "模型路由器未初始化。"},
        )
    base_settings = runtime.llm_router.settings
    override: LlmSettings | None = None
    if body.profile_id and runtime.llm_config_repo is not None:
        prof = await runtime.llm_config_repo.get_profile(body.profile_id)
        if prof is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "MODEL_PROFILE_NOT_FOUND",
                    "message": f"模型配置 '{body.profile_id}' 不存在。",
                },
            )
        expected = "embedding" if body.role is ModelRole.EMBED else "chat"
        if prof.model_type != expected:
            raise RecoverableToolError(
                "INVALID_MODEL_TYPE_FOR_ROLE",
                f"角色 '{body.role.value}' 只能测试 '{expected}' 类型模型。",
            )
        api_key: SecretStr | None = None
        if prof.encrypted_api_key and runtime.cipher is not None:
            api_key = SecretStr(runtime.cipher.decrypt(prof.encrypted_api_key))
        override = _build_override_for_profile(
            base_settings,
            body.role,
            prof.base_url,
            api_key,
            prof.model,
            body.timeout_sec or prof.timeout_sec,
        )
    elif any(v is not None for v in (body.base_url, body.api_key, body.model, body.timeout_sec)):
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
    "ModelProfileUpsertPayload",
    "ModelSlotInputPayload",
    "ModelsConfigResponse",
    "SaveModelsConfigRequest",
    "TestModelRoleRequest",
    "router",
]
