"""Encrypted PostgreSQL repository for unified 4-role LLM/Embedding configurations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, field_validator
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher
from datapilot.db.tables import llm_model_configs
from datapilot.llm.config import REDACTED_SECRET, LlmSettings, ModelRole

type LlmRoleSlot = Literal["default", "reasoning", "fast", "embed", "judge"]

LLM_ROLE_SLOTS: tuple[LlmRoleSlot, ...] = ("default", "reasoning", "fast", "embed", "judge")


def _clean_optional(value: object) -> object:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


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


class LlmModelConfigInput(BaseModel):
    """Validated write payload for a single LLM/Embedding role slot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
    base_url: str | None = None
    api_key: SecretStr | None = Field(default=None, repr=False)
    clear_api_key: bool = False
    model: str | None = None
    timeout_sec: float | None = Field(default=None, gt=0.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)

    @field_validator("base_url", "model", mode="before")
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
    """Persisted DB row in llm_model_configs with encrypted API key only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool = True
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
    """Redacted frontend summary combining DB config and effective PG-over-env resolution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role_key: LlmRoleSlot
    enabled: bool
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


def _row_to_record(row: Mapping[Any, Any]) -> LlmModelConfigRecord:
    return LlmModelConfigRecord(
        role_key=row["role_key"],
        enabled=bool(row["enabled"]),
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
    """Async SQLAlchemy Core repository managing encrypted 4-role LLM/Embed configs."""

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
        """Encrypt new keys, preserve omitted existing keys, and upsert all provided slots."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:
            existing_rows = (
                (await conn.execute(select(llm_model_configs).with_for_update())).mappings().all()
            )
            existing = {str(r["role_key"]): _row_to_record(r) for r in existing_rows}
            for item in slots:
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

    def merge_effective_settings(
        self,
        env_settings: LlmSettings,
        records: Mapping[LlmRoleSlot, LlmModelConfigRecord],
    ) -> LlmSettings:
        """Merge PG records over env defaults while keeping EMBED strictly opt-in."""
        default_rec = records.get("default")
        use_default_db = default_rec is not None and default_rec.enabled

        base_url = (
            default_rec.base_url if use_default_db and default_rec else None
        ) or env_settings.base_url
        api_key = (
            self._decrypt_optional(default_rec.encrypted_api_key)
            if use_default_db and default_rec and default_rec.encrypted_api_key
            else env_settings.api_key
        )
        model = (
            default_rec.model if use_default_db and default_rec else None
        ) or env_settings.model
        timeout_sec = (
            default_rec.timeout_sec if use_default_db and default_rec else None
        ) or env_settings.timeout_sec
        max_retries = (
            default_rec.max_retries
            if use_default_db and default_rec and default_rec.max_retries is not None
            else env_settings.max_retries
        )

        merged: dict[str, Any] = {
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "timeout_sec": timeout_sec,
            "max_retries": max_retries,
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

            active_rec = rec if (rec is not None and rec.enabled) else None
            merged[f"{slot}_base_url"] = (
                active_rec.base_url if active_rec is not None else None
            ) or env_url
            merged[f"{slot}_api_key"] = (
                self._decrypt_optional(active_rec.encrypted_api_key)
                if active_rec is not None and active_rec.encrypted_api_key
                else env_key
            )
            merged[f"{slot}_model"] = (
                active_rec.model if active_rec is not None else None
            ) or env_model

        return LlmSettings.model_construct(**merged)

    async def build_effective_settings(self, env_settings: LlmSettings) -> LlmSettings:
        """Load DB configs and compute effective LlmSettings (PG-over-env precedence)."""
        records = await self.list_records()
        return self.merge_effective_settings(env_settings, records)

    def build_summaries(
        self,
        env_settings: LlmSettings,
        records: Mapping[LlmRoleSlot, LlmModelConfigRecord],
    ) -> list[LlmRoleConfigSummary]:
        """Build UI-safe masked summaries for default + all 4 logical model roles."""
        effective = self.merge_effective_settings(env_settings, records)
        summaries: list[LlmRoleConfigSummary] = []

        for slot in LLM_ROLE_SLOTS:
            rec = records.get(slot)
            db_preview: str | None = None
            if rec is not None and rec.encrypted_api_key and self._cipher is not None:
                db_preview = mask_api_key_preview(self._cipher.decrypt(rec.encrypted_api_key))

            if slot == "default":
                has_env = bool(env_settings.base_url or env_settings.model or env_settings.api_key)
                source: Literal["db", "env", "unset"] = (
                    "db"
                    if rec is not None
                    and rec.enabled
                    and (rec.base_url or rec.model or rec.encrypted_api_key)
                    else ("env" if has_env else "unset")
                )
                eff_has_key = effective.api_key is not None
                eff_enabled = bool(effective.base_url and effective.model and eff_has_key)
                summaries.append(
                    LlmRoleConfigSummary(
                        role_key="default",
                        enabled=rec.enabled if rec is not None else True,
                        base_url=rec.base_url if rec is not None else None,
                        model=rec.model if rec is not None else None,
                        has_api_key=bool(rec and rec.encrypted_api_key),
                        api_key_preview=db_preview,
                        timeout_sec=(rec.timeout_sec if rec is not None else effective.timeout_sec),
                        max_retries=(rec.max_retries if rec is not None else effective.max_retries),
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
                and (rec.base_url or rec.model or rec.encrypted_api_key or not rec.enabled)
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
                    base_url=rec.base_url if rec is not None else None,
                    model=rec.model if rec is not None else None,
                    has_api_key=bool(rec and rec.encrypted_api_key),
                    api_key_preview=db_preview,
                    timeout_sec=rec.timeout_sec if rec is not None else None,
                    max_retries=rec.max_retries if rec is not None else None,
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
    "LlmRoleConfigSummary",
    "LlmRoleSlot",
    "mask_api_key_preview",
]
