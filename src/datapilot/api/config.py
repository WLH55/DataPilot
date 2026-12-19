"""Environment-driven API configuration for authentication, CSRF, and snapshot bounds."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
)


def normalize_origin(raw_origin: str) -> str | None:
    """Normalize an HTTP(S) Origin header or allowlist entry to canonical scheme://host[:port]."""
    cleaned = raw_origin.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    if parsed.path not in {"", "/"}:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    if port is None or is_default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _parse_origins(value: Any) -> tuple[str, ...]:
    items: Sequence[Any]
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ()
        if raw.startswith("["):
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError("allowed_origins JSON array is malformed.") from exc
            if not isinstance(decoded, list):
                raise ValueError("allowed_origins JSON value must be a list of origin strings.")
            items = decoded
        else:
            items = [part for part in raw.split(",") if part.strip()]
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = value
    else:
        raise ValueError("allowed_origins must be a CSV string or sequence of origin URLs.")

    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"Origin entry must be a string, got {type(item).__name__}.")
        origin = normalize_origin(item)
        if origin is None:
            raise ValueError(f"Invalid HTTP(S) origin: {item!r}")
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return tuple(normalized)


class ApiSettings(BaseSettings):
    """Frozen runtime settings for DataPilot's FastAPI workbench and auth layer."""

    model_config = SettingsConfigDict(env_prefix="DATAPILOT_", extra="ignore", frozen=True)

    app_env: Literal["dev", "test", "staging", "prod"] = "dev"
    session_cookie_name: str = "dp_session"
    session_ttl_hours: int = Field(default=168, ge=1)
    allowed_origins: Annotated[tuple[str, ...], NoDecode] = _DEFAULT_ALLOWED_ORIGINS
    csrf_header_name: str = "X-Requested-With"
    csrf_header_value: str = "DataPilot"
    bootstrap_admin_email: str | None = None
    bootstrap_admin_password: SecretStr | None = None
    bootstrap_admin_name: str = "System Admin"
    bootstrap_admin_dept: str = "platform"
    enable_dev_demo_hints: bool = False
    parquet_dir: str = ".datapilot_data/query_results"
    max_snapshot_rows: int = Field(default=2000, ge=1, le=10000)
    max_snapshot_cell_chars: int = Field(default=200, ge=32, le=2000)

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _validate_allowed_origins(cls, value: Any) -> tuple[str, ...]:
        return _parse_origins(value)

    @field_validator("session_cookie_name")
    @classmethod
    def _validate_cookie_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not _COOKIE_NAME_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid session cookie name: {value!r}")
        return cleaned

    @field_validator(
        "csrf_header_name",
        "csrf_header_value",
        "bootstrap_admin_name",
        "bootstrap_admin_dept",
        "parquet_dir",
    )
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Configuration text setting must be non-empty.")
        return cleaned

    @field_validator("bootstrap_admin_email", mode="before")
    @classmethod
    def _normalize_optional_email(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("bootstrap_admin_email must be a string.")
        cleaned = value.strip()
        return cleaned or None

    @field_validator("bootstrap_admin_password", mode="before")
    @classmethod
    def _normalize_optional_password(cls, value: Any) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if not raw.strip():
            return None
        return SecretStr(raw)

    @property
    def cookie_secure(self) -> bool:
        """Require HTTPS-only Secure cookies in staging and production."""
        return self.app_env in {"staging", "prod"}

    @property
    def dev_mode_enabled(self) -> bool:
        """Return True only in local dev and automated test environments."""
        return self.app_env in {"dev", "test"}


__all__ = [
    "ApiSettings",
    "normalize_origin",
]
