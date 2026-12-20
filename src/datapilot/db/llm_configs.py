"""Encrypted PostgreSQL repository for reusable LLM model profiles and 4-role bindings."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import CredentialCipher
from datapilot.db.tables import llm_model_configs, llm_model_profiles
from datapilot.llm.config import REDACTED_SECRET, LlmSettings, ModelRole

type LlmRoleSlot = Literal["default", "reasoning", "fast", "embed", "judge"]
type ModelProfileType = Literal["chat", "embedding"]

LLM_ROLE_SLOTS: tuple[LlmRoleSlot, ...] = ("default", "reasoning", "fast", "embed", "judge")


def _clean_optional(value: object) -> object:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


def _clean_required(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be non-empty.")
    return value.strip()


def _clean_optional_secret(value: object) -> object:
    if isinstance(value, SecretStr):
        cleaned = value.get_secret_value().strip()
        return SecretStr(cleaned) if cleaned else None
    if isinstance(value, str):
        cleaned = value.strip()
        return SecretStr(cleaned) if cleaned else None
    return value


def mask_api_key_preview(raw_key: str | None) -> str | None:
    """Return a non-recoverable preview string for UI display (never exposes raw secret)."""
    if not raw_key:
        return None
    cleaned = raw_key.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 8:
        return REDACTED_SECRET
    return f"{cleaned[:4]}****{cleaned[-4:]}"


def expected_profile_type_for_slot(slot: LlmRoleSlot) -> ModelProfileType:
    """Return required ModelProfileType ('embedding' for embed slot, 'chat' otherwise)."""
    return "embedding" if slot == "embed" else "chat"


class LlmModelProfileInput(BaseModel):
    """Validated create/update payload for a reusable model profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    model_type: ModelProfileType = "chat"
    base_url: str = Field(min_length=1, max_length=512)
    api_key: SecretStr | None = Field(default=None, repr=False)
    clear_api_key: bool = False
    model: str = Field(min_length=1, max_length=256)
    timeout_sec: float | None = Field(default=None, gt=0.0, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    description: str = Field(default="", max_length=500)

    @field_validator("name", "base_url", "model", mode="before")
    @classmethod
    def _strip_required_fields(cls, value: object, info: Any) -> str:
        return _clean_required(value, str(info.field_name))

    @field_validator("description", mode="before")
    @classmethod
    def _strip_desc(cls, value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_optional_secret(cls, value: object) -> object:
        return _clean_optional_secret(value)

    @field_serializer("api_key", when_used="always")
    def _redact_api_key(self, value: SecretStr | None) -> str | None:
        return REDACTED_SECRET if value is not None else None


class LlmModelProfileRecord(BaseModel):
    """Persisted DB row in llm_model_profiles storing encrypted API key only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    model_type: ModelProfileType
    base_url: str
    encrypted_api_key: str | None = Field(default=None, repr=False)
    model: str
    timeout_sec: float | None = None
    max_retries: int | None = None
    description: str = ""
    created_by: str = ""
    updated_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_serializer("encrypted_api_key", when_used="always")
    def _redact_encrypted_key(self, value: str | None) -> str | None:
        return REDACTED_SECRET if value is not None else None


class LlmModelProfileSummary(BaseModel):
    """UI-safe masked summary for a reusable model profile and its active role bindings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    model_type: ModelProfileType
    base_url: str
    model: str
    has_api_key: bool = False
    api_key_preview: str | None = None
    timeout_sec: float | None = None
    max_retries: int | None = None
    description: str = ""
    bound_roles: tuple[LlmRoleSlot, ...] = ()
    created_by: str = ""
    updated_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class LlmModelConfigInput(BaseModel):
    """Validated write payload for a single LLM/Embedding role slot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
    profile_id: str | None = None
    base_url: str | None = None
    api_key: SecretStr | None = Field(default=None, repr=False)
    clear_api_key: bool = False
    model: str | None = None
    timeout_sec: float | None = Field(default=None, gt=0.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)

    @field_validator("profile_id", "base_url", "model", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: object) -> object:
        return _clean_optional(value)

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_optional_secret(cls, value: object) -> object:
        return _clean_optional_secret(value)

    @field_serializer("api_key", when_used="always")
    def _redact_api_key(self, value: SecretStr | None) -> str | None:
        return REDACTED_SECRET if value is not None else None


class LlmModelConfigRecord(BaseModel):
    """Persisted DB row in llm_model_configs with optional profile binding & legacy inline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
    profile_id: str | None = None
    base_url: str | None = None
    encrypted_api_key: str | None = Field(default=None, repr=False)
    model: str | None = None
    timeout_sec: float | None = None
    max_retries: int | None = None
    updated_by: str = ""
    updated_at: datetime | None = None

    @field_serializer("encrypted_api_key", when_used="always")
    def _redact_encrypted_key(self, value: str | None) -> str | None:
        return REDACTED_SECRET if value is not None else None


class LlmRoleConfigSummary(BaseModel):
    """Redacted frontend summary combining profile binding, inline override, and env fallback."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool
    profile_id: str | None = None
    bound_profile_name: str | None = None
    base_url: str | None = None
    model: str | None = None
    has_api_key: bool = False
    api_key_preview: str | None = None
    timeout_sec: float | None = None
    max_retries: int | None = None
    source: Literal["db", "env", "unset"] = "unset"
    effective_enabled: bool = False
    effective_base_url: str | None = None
    effective_model: str | None = None
    effective_has_api_key: bool = False
    updated_by: str = ""
    updated_at: datetime | None = None


def _row_to_profile(row: Mapping[Any, Any]) -> LlmModelProfileRecord:
    return LlmModelProfileRecord(
        id=str(row["id"]),
        name=str(row["name"]),
        model_type=row["model_type"],
        base_url=str(row["base_url"]),
        encrypted_api_key=(
            str(row["encrypted_api_key"]) if row["encrypted_api_key"] is not None else None
        ),
        model=str(row["model"]),
        timeout_sec=float(row["timeout_sec"]) if row["timeout_sec"] is not None else None,
        max_retries=int(row["max_retries"]) if row["max_retries"] is not None else None,
        description=str(row["description"] or ""),
        created_by=str(row["created_by"] or ""),
        updated_by=str(row["updated_by"] or ""),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def _row_to_record(row: Mapping[Any, Any]) -> LlmModelConfigRecord:
    return LlmModelConfigRecord(
        role_key=row["role_key"],
        enabled=bool(row["enabled"]),
        profile_id=str(row["profile_id"]) if row.get("profile_id") is not None else None,
        base_url=str(row["base_url"]) if row["base_url"] is not None else None,
        encrypted_api_key=(
            str(row["encrypted_api_key"]) if row["encrypted_api_key"] is not None else None
        ),
        model=str(row["model"]) if row["model"] is not None else None,
        timeout_sec=float(row["timeout_sec"]) if row["timeout_sec"] is not None else None,
        max_retries=int(row["max_retries"]) if row["max_retries"] is not None else None,
        updated_by=str(row["updated_by"] or ""),
        updated_at=row.get("updated_at"),
    )


class LlmConfigRepository:
    """Async SQLAlchemy Core repository managing encrypted model profiles and 4-role bindings."""

    def __init__(self, engine: AsyncEngine, cipher: CredentialCipher | None) -> None:
        self._engine = engine
        self._cipher = cipher

    def _require_cipher(self) -> CredentialCipher:
        if self._cipher is None:
            raise FailClosedError(
                "SECRET_KEY_NOT_CONFIGURED",
                "DATAPILOT_SECRET_KEYS must be configured to encrypt or decrypt LLM API keys.",
            )
        return self._cipher

    def _decrypt_optional(self, encrypted: str | None) -> SecretStr | None:
        if not encrypted:
            return None
        cipher = self._require_cipher()
        return SecretStr(cipher.decrypt(encrypted))

    def _preview_encrypted(self, encrypted: str | None) -> str | None:
        if not encrypted or self._cipher is None:
            return None
        return mask_api_key_preview(self._cipher.decrypt(encrypted))

    # ------------------------------------------------------------------
    # Reusable Model Profile Pool CRUD
    # ------------------------------------------------------------------

    async def list_profiles(self) -> dict[str, LlmModelProfileRecord]:
        """Return all stored llm_model_profiles keyed by profile ID."""
        stmt = select(llm_model_profiles).order_by(
            llm_model_profiles.c.model_type.asc(),
            llm_model_profiles.c.name.asc(),
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        result: dict[str, LlmModelProfileRecord] = {}
        for row in rows:
            rec = _row_to_profile(row)
            result[rec.id] = rec
        return result

    async def get_profile(self, profile_id: str) -> LlmModelProfileRecord | None:
        """Fetch one model profile by ID."""
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(llm_model_profiles).where(llm_model_profiles.c.id == profile_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
        return _row_to_profile(row) if row is not None else None

    async def create_profile(
        self,
        payload: LlmModelProfileInput,
        *,
        actor_id: str,
    ) -> LlmModelProfileRecord:
        """Encrypt API key and create a reusable model profile."""
        now = datetime.now(UTC)
        profile_id = str(uuid.uuid4())
        enc_key = (
            self._require_cipher().encrypt(payload.api_key.get_secret_value())
            if payload.api_key is not None
            else None
        )
        stmt = (
            pg_insert(llm_model_profiles)
            .values(
                id=profile_id,
                name=payload.name,
                model_type=payload.model_type,
                base_url=payload.base_url,
                encrypted_api_key=enc_key,
                model=payload.model,
                timeout_sec=payload.timeout_sec,
                max_retries=payload.max_retries,
                description=payload.description,
                created_by=actor_id,
                updated_by=actor_id,
                created_at=now,
                updated_at=now,
            )
            .returning(llm_model_profiles)
        )
        try:
            async with self._engine.begin() as conn:
                row = (await conn.execute(stmt)).mappings().one()
        except IntegrityError as exc:
            raise FailClosedError(
                "MODEL_PROFILE_NAME_EXISTS",
                f"模型配置名称 '{payload.name}' 已存在，请换一个名称。",
            ) from exc
        return _row_to_profile(row)

    async def update_profile(
        self,
        profile_id: str,
        payload: LlmModelProfileInput,
        *,
        actor_id: str,
    ) -> LlmModelProfileRecord:
        """Update a model profile, preserving existing key unless replaced or cleared."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            prev_row = (
                (
                    await conn.execute(
                        select(llm_model_profiles)
                        .where(llm_model_profiles.c.id == profile_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if prev_row is None:
                raise RecoverableToolError(
                    "MODEL_PROFILE_NOT_FOUND",
                    f"模型配置 '{profile_id}' 不存在。",
                )
            prev = _row_to_profile(prev_row)
            if payload.model_type != prev.model_type:
                bound_rows = (
                    (
                        await conn.execute(
                            select(llm_model_configs.c.role_key).where(
                                llm_model_configs.c.profile_id == profile_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for rk in bound_rows:
                    if expected_profile_type_for_slot(rk) != payload.model_type:
                        raise RecoverableToolError(
                            "INVALID_MODEL_TYPE_FOR_ROLE",
                            f"模型 '{prev.name}' 已绑定到角色 '{rk}'，无法改为不兼容类型 "
                            f"'{payload.model_type}'。",
                        )
            if payload.clear_api_key:
                enc_key: str | None = None
            elif payload.api_key is not None:
                enc_key = self._require_cipher().encrypt(payload.api_key.get_secret_value())
            else:
                enc_key = prev.encrypted_api_key

            stmt = (
                update(llm_model_profiles)
                .where(llm_model_profiles.c.id == profile_id)
                .values(
                    name=payload.name,
                    model_type=payload.model_type,
                    base_url=payload.base_url,
                    encrypted_api_key=enc_key,
                    model=payload.model,
                    timeout_sec=payload.timeout_sec,
                    max_retries=payload.max_retries,
                    description=payload.description,
                    updated_by=actor_id,
                    updated_at=now,
                )
                .returning(llm_model_profiles)
            )
            try:
                updated_row = (await conn.execute(stmt)).mappings().one()
            except IntegrityError as exc:
                raise FailClosedError(
                    "MODEL_PROFILE_NAME_EXISTS",
                    f"模型配置名称 '{payload.name}' 已被占用。",
                ) from exc
        return _row_to_profile(updated_row)

    async def delete_profile(self, profile_id: str) -> bool:
        """Delete an unbound model profile; fail with 409 MODEL_PROFILE_IN_USE if referenced."""
        async with self._engine.begin() as conn:
            bound_roles = sorted(
                str(rk)
                for rk in (
                    await conn.execute(
                        select(llm_model_configs.c.role_key).where(
                            llm_model_configs.c.profile_id == profile_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            if bound_roles:
                raise FailClosedError(
                    "MODEL_PROFILE_IN_USE",
                    f"该模型当前正被角色 [{', '.join(bound_roles)}] 使用，请先解绑或切换后再删除。",
                    details={"bound_roles": bound_roles},
                )
            res = await conn.execute(
                delete(llm_model_profiles).where(llm_model_profiles.c.id == profile_id)
            )
        return (res.rowcount or 0) > 0

    def build_profile_summaries(
        self,
        profiles: Mapping[str, LlmModelProfileRecord],
        records: Mapping[LlmRoleSlot, LlmModelConfigRecord],
    ) -> list[LlmModelProfileSummary]:
        """Build masked UI summaries including the list of roles bound to each profile."""
        roles_by_profile: dict[str, list[LlmRoleSlot]] = {}
        for slot in LLM_ROLE_SLOTS:
            rec = records.get(slot)
            if rec is not None and rec.profile_id:
                roles_by_profile.setdefault(rec.profile_id, []).append(slot)
        items: list[LlmModelProfileSummary] = []
        for prof in profiles.values():
            items.append(
                LlmModelProfileSummary(
                    id=prof.id,
                    name=prof.name,
                    model_type=prof.model_type,
                    base_url=prof.base_url,
                    model=prof.model,
                    has_api_key=bool(prof.encrypted_api_key),
                    api_key_preview=self._preview_encrypted(prof.encrypted_api_key),
                    timeout_sec=prof.timeout_sec,
                    max_retries=prof.max_retries,
                    description=prof.description,
                    bound_roles=tuple(roles_by_profile.get(prof.id, ())),
                    created_by=prof.created_by,
                    updated_by=prof.updated_by,
                    created_at=prof.created_at,
                    updated_at=prof.updated_at,
                )
            )
        items.sort(key=lambda item: (0 if item.model_type == "chat" else 1, item.name.lower()))
        return items

    # ------------------------------------------------------------------
    # Role Slot Bindings & Effective Settings Resolution
    # ------------------------------------------------------------------

    async def list_records(self) -> dict[LlmRoleSlot, LlmModelConfigRecord]:
        """Return all stored llm_model_configs keyed by role slot."""
        async with self._engine.connect() as conn:
            rows = (await conn.execute(select(llm_model_configs))).mappings().all()
        result: dict[LlmRoleSlot, LlmModelConfigRecord] = {}
        for row in rows:
            rec = _row_to_record(row)
            result[rec.role_key] = rec
        return result

    async def save_slots(
        self,
        slots: Sequence[LlmModelConfigInput],
        *,
        updated_by: str,
    ) -> dict[LlmRoleSlot, LlmModelConfigRecord]:
        """Validate profile_id bindings, encrypt inline keys, and upsert provided role slots."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            existing_rows = (
                (await conn.execute(select(llm_model_configs).with_for_update())).mappings().all()
            )
            existing = {str(r["role_key"]): _row_to_record(r) for r in existing_rows}

            referenced_ids = {item.profile_id for item in slots if item.profile_id}
            profiles_by_id: dict[str, LlmModelProfileRecord] = {}
            if referenced_ids:
                prof_rows = (
                    (
                        await conn.execute(
                            select(llm_model_profiles).where(
                                llm_model_profiles.c.id.in_(sorted(referenced_ids))
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                profiles_by_id = {str(r["id"]): _row_to_profile(r) for r in prof_rows}

            for item in slots:
                if item.profile_id is not None:
                    prof = profiles_by_id.get(item.profile_id)
                    if prof is None:
                        raise RecoverableToolError(
                            "MODEL_PROFILE_NOT_FOUND",
                            f"绑定的模型配置 '{item.profile_id}' 不存在。",
                        )
                    req_type = expected_profile_type_for_slot(item.role_key)
                    if prof.model_type != req_type:
                        raise RecoverableToolError(
                            "INVALID_MODEL_TYPE_FOR_ROLE",
                            f"角色 '{item.role_key}' 只能绑定 '{req_type}' 类型模型，"
                            f"但 '{prof.name}' 是 '{prof.model_type}' 类型。",
                        )

                prev = existing.get(item.role_key)
                if item.clear_api_key:
                    enc_key: str | None = None
                elif item.api_key is not None:
                    enc_key = self._require_cipher().encrypt(item.api_key.get_secret_value())
                else:
                    enc_key = prev.encrypted_api_key if prev is not None else None

                values: dict[str, Any] = {
                    "role_key": item.role_key,
                    "enabled": item.enabled,
                    "profile_id": item.profile_id,
                    "base_url": item.base_url,
                    "encrypted_api_key": enc_key,
                    "model": item.model,
                    "timeout_sec": item.timeout_sec,
                    "max_retries": item.max_retries,
                    "updated_by": updated_by,
                    "updated_at": now,
                }
                stmt = (
                    pg_insert(llm_model_configs)
                    .values(**values)
                    .on_conflict_do_update(
                        index_elements=[llm_model_configs.c.role_key],
                        set_={k: v for k, v in values.items() if k != "role_key"},
                    )
                )
                await conn.execute(stmt)
        return await self.list_records()

    async def delete_slot(self, role_key: LlmRoleSlot) -> bool:
        """Delete a stored DB override so the slot falls back cleanly to default/env."""
        async with self._engine.begin() as conn:
            res = await conn.execute(
                delete(llm_model_configs).where(llm_model_configs.c.role_key == role_key)
            )
        return (res.rowcount or 0) > 0

    def _resolve_slot_db_fields(
        self,
        rec: LlmModelConfigRecord | None,
        profiles: Mapping[str, LlmModelProfileRecord],
    ) -> tuple[str | None, str | None, str | None, float | None, int | None, str | None]:
        """Return (base_url, encrypted_api_key, model, timeout_sec, max_retries, profile_name)."""
        if rec is None or not rec.enabled:
            return None, None, None, None, None, None
        if rec.profile_id and rec.profile_id in profiles:
            prof = profiles[rec.profile_id]
            return (
                prof.base_url,
                prof.encrypted_api_key,
                prof.model,
                prof.timeout_sec,
                prof.max_retries,
                prof.name,
            )
        return (
            rec.base_url,
            rec.encrypted_api_key,
            rec.model,
            rec.timeout_sec,
            rec.max_retries,
            None,
        )

    def merge_effective_settings(
        self,
        env_settings: LlmSettings,
        records: Mapping[LlmRoleSlot, LlmModelConfigRecord],
        profiles: Mapping[str, LlmModelProfileRecord] | None = None,
    ) -> LlmSettings:
        """Merge bound profiles and legacy DB records over env defaults (EMBED opt-in)."""
        prof_map = profiles or {}
        d_url, d_enc_key, d_model, d_timeout, d_retries, _ = self._resolve_slot_db_fields(
            records.get("default"), prof_map
        )

        merged: dict[str, Any] = {
            "base_url": d_url or env_settings.base_url,
            "api_key": self._decrypt_optional(d_enc_key) if d_enc_key else env_settings.api_key,
            "model": d_model or env_settings.model,
            "timeout_sec": d_timeout if d_timeout is not None else env_settings.timeout_sec,
            "max_retries": d_retries if d_retries is not None else env_settings.max_retries,
        }
        role_slots: tuple[tuple[LlmRoleSlot, ModelRole], ...] = (
            ("reasoning", ModelRole.REASONING),
            ("fast", ModelRole.FAST),
            ("embed", ModelRole.EMBED),
            ("judge", ModelRole.JUDGE),
        )
        for slot, role in role_slots:
            rec = records.get(slot)
            env_url = getattr(env_settings, f"{slot}_base_url")
            env_key = getattr(env_settings, f"{slot}_api_key")
            env_model = getattr(env_settings, f"{slot}_model")

            if role is ModelRole.EMBED and rec is not None and not rec.enabled:
                merged[f"{slot}_base_url"] = None
                merged[f"{slot}_api_key"] = None
                merged[f"{slot}_model"] = None
                continue

            r_url, r_enc_key, r_model, _rt, _rr, _rp = self._resolve_slot_db_fields(rec, prof_map)
            merged[f"{slot}_base_url"] = r_url or env_url
            merged[f"{slot}_api_key"] = self._decrypt_optional(r_enc_key) if r_enc_key else env_key
            merged[f"{slot}_model"] = r_model or env_model

        return LlmSettings.model_construct(**merged)

    async def build_effective_settings(self, env_settings: LlmSettings) -> LlmSettings:
        """Load DB profiles & slot bindings and compute effective LlmSettings."""
        records = await self.list_records()
        profiles = await self.list_profiles()
        return self.merge_effective_settings(env_settings, records, profiles)

    def build_summaries(
        self,
        env_settings: LlmSettings,
        records: Mapping[LlmRoleSlot, LlmModelConfigRecord],
        profiles: Mapping[str, LlmModelProfileRecord] | None = None,
    ) -> list[LlmRoleConfigSummary]:
        """Build UI-safe masked summaries for default + all 4 logical model roles."""
        prof_map = profiles or {}
        effective = self.merge_effective_settings(env_settings, records, prof_map)
        summaries: list[LlmRoleConfigSummary] = []

        for slot in LLM_ROLE_SLOTS:
            rec = records.get(slot)
            bound_prof = (
                prof_map.get(rec.profile_id)
                if (rec is not None and rec.profile_id is not None)
                else None
            )
            preview_enc = (
                bound_prof.encrypted_api_key
                if bound_prof is not None
                else (rec.encrypted_api_key if rec is not None else None)
            )
            db_preview = self._preview_encrypted(preview_enc)

            if slot == "default":
                has_env = bool(env_settings.base_url or env_settings.model or env_settings.api_key)
                has_db = bool(
                    rec is not None
                    and rec.enabled
                    and (
                        bound_prof is not None or rec.base_url or rec.model or rec.encrypted_api_key
                    )
                )
                source: Literal["db", "env", "unset"] = (
                    "db" if has_db else ("env" if has_env else "unset")
                )
                eff_has_key = effective.api_key is not None
                eff_enabled = bool(effective.base_url and effective.model and eff_has_key)
                summaries.append(
                    LlmRoleConfigSummary(
                        role_key="default",
                        enabled=rec.enabled if rec is not None else True,
                        profile_id=rec.profile_id if rec is not None else None,
                        bound_profile_name=bound_prof.name if bound_prof is not None else None,
                        base_url=(
                            bound_prof.base_url
                            if bound_prof is not None
                            else (rec.base_url if rec is not None else None)
                        ),
                        model=(
                            bound_prof.model
                            if bound_prof is not None
                            else (rec.model if rec is not None else None)
                        ),
                        has_api_key=bool(preview_enc),
                        api_key_preview=db_preview,
                        timeout_sec=(
                            bound_prof.timeout_sec
                            if bound_prof is not None and bound_prof.timeout_sec is not None
                            else (rec.timeout_sec if rec is not None else effective.timeout_sec)
                        ),
                        max_retries=(
                            bound_prof.max_retries
                            if bound_prof is not None and bound_prof.max_retries is not None
                            else (rec.max_retries if rec is not None else effective.max_retries)
                        ),
                        source=source,
                        effective_enabled=eff_enabled,
                        effective_base_url=effective.base_url,
                        effective_model=effective.model,
                        effective_has_api_key=eff_has_key,
                        updated_by=rec.updated_by if rec is not None else "",
                        updated_at=rec.updated_at if rec is not None else None,
                    )
                )
                continue

            role = ModelRole(slot)
            env_has_override = bool(
                getattr(env_settings, f"{slot}_base_url")
                or getattr(env_settings, f"{slot}_model")
                or getattr(env_settings, f"{slot}_api_key")
            )
            db_has_override = bool(
                rec is not None
                and (
                    bound_prof is not None
                    or rec.base_url
                    or rec.model
                    or rec.encrypted_api_key
                    or not rec.enabled
                )
            )
            role_source: Literal["db", "env", "unset"] = (
                "db" if db_has_override else ("env" if env_has_override else "unset")
            )
            try:
                resolved = effective.resolve_role(role)
                eff_url: str | None = resolved.base_url
                eff_model: str | None = resolved.model
                eff_has_key = True
                eff_enabled = True
            except FailClosedError:
                eff_url = getattr(effective, f"{slot}_base_url") or effective.base_url
                eff_model = (
                    getattr(effective, f"{slot}_model")
                    if role is ModelRole.EMBED
                    else (getattr(effective, f"{slot}_model") or effective.model)
                )
                eff_has_key = (
                    getattr(effective, f"{slot}_api_key") or effective.api_key
                ) is not None
                eff_enabled = False

            default_enabled = effective.is_embed_configured if role is ModelRole.EMBED else True
            summaries.append(
                LlmRoleConfigSummary(
                    role_key=slot,
                    enabled=rec.enabled if rec is not None else default_enabled,
                    profile_id=rec.profile_id if rec is not None else None,
                    bound_profile_name=bound_prof.name if bound_prof is not None else None,
                    base_url=(
                        bound_prof.base_url
                        if bound_prof is not None
                        else (rec.base_url if rec is not None else None)
                    ),
                    model=(
                        bound_prof.model
                        if bound_prof is not None
                        else (rec.model if rec is not None else None)
                    ),
                    has_api_key=bool(preview_enc),
                    api_key_preview=db_preview,
                    timeout_sec=(
                        bound_prof.timeout_sec
                        if bound_prof is not None and bound_prof.timeout_sec is not None
                        else (rec.timeout_sec if rec is not None else None)
                    ),
                    max_retries=(
                        bound_prof.max_retries
                        if bound_prof is not None and bound_prof.max_retries is not None
                        else (rec.max_retries if rec is not None else None)
                    ),
                    source=role_source,
                    effective_enabled=eff_enabled,
                    effective_base_url=eff_url,
                    effective_model=eff_model,
                    effective_has_api_key=eff_has_key,
                    updated_by=rec.updated_by if rec is not None else "",
                    updated_at=rec.updated_at if rec is not None else None,
                )
            )
        return summaries


__all__ = [
    "LLM_ROLE_SLOTS",
    "LlmConfigRepository",
    "LlmModelConfigInput",
    "LlmModelConfigRecord",
    "LlmModelProfileInput",
    "LlmModelProfileRecord",
    "LlmModelProfileSummary",
    "LlmRoleConfigSummary",
    "LlmRoleSlot",
    "ModelProfileType",
    "expected_profile_type_for_slot",
    "mask_api_key_preview",
]
