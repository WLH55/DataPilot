"""Runtime configuration for the DataPilot governance FastAPI application."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from datapilot.core.contracts import DUCKDB_MEMORY_LIMIT_RE
from datapilot.core.env import AppEnv, resolve_env_files

DEFAULT_LOG_DIR = ".datapilot_data/logs"
DEFAULT_LOG_MAX_BYTES = 50 * 1024 * 1024
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["auto", "console", "json"]


class ApiSettings(BaseSettings):
    """Environment-backed settings for the FastAPI semantic governance service."""

    model_config = SettingsConfigDict(
        env_prefix="DATAPILOT_",
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    env: AppEnv = "dev"
    database_url: str = "postgresql+psycopg://postgres@127.0.0.1:5432/datapilot"
    secret_keys: str | None = Field(default=None, repr=False)
    admin_token: str | None = Field(default=None, repr=False)
    dev_allow_anonymous: bool = False
    drift_patrol_interval_minutes: int = Field(default=0, ge=0, le=10080)
    max_query_rows: int = Field(default=10_000, ge=1, le=100_000)
    parquet_dir: str = ".datapilot_data/parquet"
    parquet_ttl_hours: int = Field(default=24, ge=1, le=720)
    duckdb_memory_limit: str = "512MB"
    duckdb_threads: int = Field(default=2, ge=1, le=16)
    duckdb_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    log_level: LogLevel = "INFO"
    log_dir: str | None = None
    log_format: LogFormat = "auto"
    log_max_bytes: int = Field(
        default=DEFAULT_LOG_MAX_BYTES,
        ge=1024,
        le=1024 * 1024 * 1024,
    )
    log_retention_days: int = Field(default=14, ge=1, le=365)
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("log_format", mode="before")
    @classmethod
    def _normalize_log_format(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    def resolve_log_dir(self) -> str | None:
        """Resolve effective log directory: test disables by default; empty string disables."""
        if self.log_dir is not None:
            cleaned = self.log_dir.strip()
            return cleaned or None
        if self.env == "test":
            return None
        return DEFAULT_LOG_DIR

    @field_validator("duckdb_memory_limit")
    @classmethod
    def _validate_duckdb_memory_limit(cls, value: str) -> str:
        cleaned = value.strip()
        if not DUCKDB_MEMORY_LIMIT_RE.match(cleaned):
            raise ValueError(
                "DATAPILOT_DUCKDB_MEMORY_LIMIT 格式无效，须为如 512MB、1GB、256MiB 的正整数内存上限"
            )
        return cleaned

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Resolve layered `.env*` files dynamically at instantiation time."""
        del dotenv_settings
        env_files = resolve_env_files()
        if env_files:
            layered_dotenv = DotEnvSettingsSource(
                settings_cls,
                env_file=env_files,
                env_file_encoding="utf-8-sig",
            )
            return (init_settings, env_settings, layered_dotenv, file_secret_settings)
        return (init_settings, env_settings, file_secret_settings)

    @model_validator(mode="after")
    def _validate_prod_safety(self) -> Self:
        if self.env == "prod" and self.dev_allow_anonymous:
            raise ValueError(
                "生产环境 (DATAPILOT_ENV=prod) 禁止开启 DATAPILOT_DEV_ALLOW_ANONYMOUS=true"
            )
        return self
