"""Four-role OpenAI-compatible LLM endpoint configuration with opt-in embeddings."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from datapilot.core.errors import FailClosedError

REDACTED_SECRET = "**********"


class ModelRole(StrEnum):
    """Logical model roles decoupled from concrete provider deployments."""

    REASONING = "reasoning"
    FAST = "fast"
    EMBED = "embed"
    JUDGE = "judge"


def _normalize_optional_str(value: object) -> object:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


def _normalize_optional_secret(value: object) -> object:
    if isinstance(value, SecretStr):
        cleaned = value.get_secret_value().strip()
        return SecretStr(cleaned) if cleaned else None
    if isinstance(value, str):
        cleaned = value.strip()
        return SecretStr(cleaned) if cleaned else None
    return value


class RoleEndpointConfig(BaseModel):
    """Resolved immutable OpenAI-compatible endpoint settings for a single model role."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: ModelRole
    base_url: str
    api_key: SecretStr
    model: str
    timeout_sec: float = Field(default=60.0, gt=0.0)
    max_retries: int = Field(default=3, ge=0)

    @field_validator("base_url", "model")
    @classmethod
    def _validate_non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Endpoint field must be non-empty.")
        return cleaned

    @field_validator("api_key")
    @classmethod
    def _validate_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        cleaned = value.get_secret_value().strip()
        if not cleaned:
            raise ValueError("API key must be non-empty.")
        return SecretStr(cleaned)

    @field_serializer("api_key", when_used="always")
    def _redact_api_key(self, _value: SecretStr) -> str:
        return REDACTED_SECRET

    def __repr__(self) -> str:
        return (
            f"RoleEndpointConfig(role={self.role.value!r}, base_url={self.base_url!r}, "
            f"api_key={REDACTED_SECRET!r}, model={self.model!r}, "
            f"timeout_sec={self.timeout_sec}, max_retries={self.max_retries})"
        )

    __str__ = __repr__


class LlmSettings(BaseSettings):
    """Environment-driven four-role LLM settings with single-default chat fallback."""

    model_config = SettingsConfigDict(env_prefix="DATAPILOT_LLM_", extra="ignore", frozen=True)

    base_url: str | None = None
    api_key: SecretStr | None = None
    model: str | None = None
    timeout_sec: float = Field(default=60.0, gt=0.0)
    max_retries: int = Field(default=3, ge=0)

    reasoning_base_url: str | None = None
    reasoning_api_key: SecretStr | None = None
    reasoning_model: str | None = None

    fast_base_url: str | None = None
    fast_api_key: SecretStr | None = None
    fast_model: str | None = None

    embed_base_url: str | None = None
    embed_api_key: SecretStr | None = None
    embed_model: str | None = None

    judge_base_url: str | None = None
    judge_api_key: SecretStr | None = None
    judge_model: str | None = None

    @field_validator(
        "base_url",
        "model",
        "reasoning_base_url",
        "reasoning_model",
        "fast_base_url",
        "fast_model",
        "embed_base_url",
        "embed_model",
        "judge_base_url",
        "judge_model",
        mode="before",
    )
    @classmethod
    def _clean_optional_strings(cls, value: object) -> object:
        return _normalize_optional_str(value)

    @field_validator(
        "api_key",
        "reasoning_api_key",
        "fast_api_key",
        "embed_api_key",
        "judge_api_key",
        mode="before",
    )
    @classmethod
    def _clean_optional_secrets(cls, value: object) -> object:
        return _normalize_optional_secret(value)

    @field_serializer(
        "api_key",
        "reasoning_api_key",
        "fast_api_key",
        "embed_api_key",
        "judge_api_key",
        when_used="always",
    )
    def _redact_optional_secret(self, value: SecretStr | None) -> str | None:
        return REDACTED_SECRET if value is not None else None

    @property
    def is_embed_configured(self) -> bool:
        """True only when embed_model is explicitly configured alongside resolvable endpoint."""
        return (
            self.embed_model is not None
            and (self.embed_base_url or self.base_url) is not None
            and (self.embed_api_key or self.api_key) is not None
        )

    def resolve_role(self, role: ModelRole) -> RoleEndpointConfig:
        """Resolve role overrides + defaults; EMBED never falls back to default chat model."""
        prefix = role.value
        role_base_url: str | None = getattr(self, f"{prefix}_base_url")
        role_api_key: SecretStr | None = getattr(self, f"{prefix}_api_key")
        role_model: str | None = getattr(self, f"{prefix}_model")
        base_url = role_base_url or self.base_url
        api_key = role_api_key or self.api_key
        model = role_model if role is ModelRole.EMBED else (role_model or self.model)
        if base_url is None or api_key is None or model is None:
            missing = [
                name
                for name, val in (("base_url", base_url), ("api_key", api_key), ("model", model))
                if val is None
            ]
            raise FailClosedError(
                "LLM_ROLE_NOT_CONFIGURED",
                f"LLM role '{role.value}' is missing required settings: {', '.join(missing)}.",
                details={"role": role.value, "missing_fields": tuple(missing)},
            )
        return RoleEndpointConfig(
            role=role,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_sec=self.timeout_sec,
            max_retries=self.max_retries,
        )
