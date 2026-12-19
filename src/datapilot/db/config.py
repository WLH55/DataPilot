"""PostgreSQL 17 connection settings with strict psycopg3 scheme validation."""

from __future__ import annotations

from pydantic import Field, field_serializer, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from datapilot.core.errors import FailClosedError

DEFAULT_DATABASE_URL = (
    "postgresql+psycopg://datapilot:datapilot_dev_local@127.0.0.1:15432/datapilot"
)
REQUIRED_URL_PREFIX = "postgresql+psycopg://"


def _extract_scheme(raw_url: str) -> str:
    if "://" in raw_url:
        return raw_url.split("://", 1)[0]
    if ":" in raw_url:
        return raw_url.split(":", 1)[0]
    return "<missing>"


class DatabaseSettings(BaseSettings):
    """Application database configuration enforcing SQLAlchemy Core + psycopg3."""

    model_config = SettingsConfigDict(env_prefix="DATAPILOT_", extra="ignore", frozen=True)

    database_url: str = Field(default=DEFAULT_DATABASE_URL, repr=False)
    pool_size: int = Field(default=5, ge=1, le=100)
    max_overflow: int = Field(default=10, ge=0, le=200)
    pool_timeout: float = Field(default=30.0, gt=0.0)
    statement_timeout_ms: int = Field(default=30_000, ge=100)

    @field_validator("database_url")
    @classmethod
    def _validate_psycopg_scheme(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not cleaned.startswith(REQUIRED_URL_PREFIX):
            scheme = _extract_scheme(cleaned) if cleaned else "<empty>"
            raise FailClosedError(
                "INVALID_DATABASE_URL",
                f"Database URL must start with '{REQUIRED_URL_PREFIX}' (got scheme '{scheme}').",
            )
        try:
            parsed = make_url(cleaned)
        except (ArgumentError, ValueError):
            raise FailClosedError(
                "INVALID_DATABASE_URL",
                "Database URL is malformed and cannot be parsed.",
            ) from None
        if parsed.drivername != "postgresql+psycopg" or not parsed.host or not parsed.database:
            raise FailClosedError(
                "INVALID_DATABASE_URL",
                "Database URL must specify postgresql+psycopg, host, and database name.",
            )
        return cleaned

    @field_serializer("database_url")
    def _redact_database_url(self, _value: str) -> str:
        return self.redacted_url()

    def redacted_url(self) -> str:
        """Return the database URL with any embedded password masked."""
        return make_url(self.database_url).render_as_string(hide_password=True)

    def __repr__(self) -> str:
        return (
            f"DatabaseSettings(database_url={self.redacted_url()!r}, "
            f"pool_size={self.pool_size}, max_overflow={self.max_overflow}, "
            f"pool_timeout={self.pool_timeout}, statement_timeout_ms={self.statement_timeout_ms})"
        )

    __str__ = __repr__
