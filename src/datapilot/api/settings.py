"""Runtime configuration for the DataPilot governance FastAPI application."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApiSettings(BaseSettings):
    """Environment-backed settings for the FastAPI semantic governance service."""

    model_config = SettingsConfigDict(
        env_prefix="DATAPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres@127.0.0.1:5432/datapilot"
    secret_keys: str | None = Field(default=None, repr=False)
    admin_token: str | None = Field(default=None, repr=False)
    dev_allow_anonymous: bool = False
    drift_patrol_interval_minutes: int = Field(default=0, ge=0, le=10080)
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
