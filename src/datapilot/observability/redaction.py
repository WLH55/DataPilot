"""Secret redaction and bounded field truncation processors for structured logs."""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any

__all__ = [
    "DEFAULT_STRING_LIMIT",
    "EXCEPTION_LIMIT",
    "QUESTION_LIMIT",
    "REDACTED",
    "SQL_LIMIT",
    "is_sensitive_key",
    "redact_and_truncate_processor",
    "scrub_secrets",
    "truncate_text",
]

REDACTED = "***"
QUESTION_LIMIT = 200
SQL_LIMIT = 1_000
DEFAULT_STRING_LIMIT = 2_000
EXCEPTION_LIMIT = 16_000
_MAX_RECURSION_DEPTH = 6

_FIELD_LIMITS: dict[str, int] = {
    "question": QUESTION_LIMIT,
    "user_question": QUESTION_LIMIT,
    "sql": SQL_LIMIT,
    "rewritten_sql": SQL_LIMIT,
    "exception": EXCEPTION_LIMIT,
    "traceback": EXCEPTION_LIMIT,
}

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "fernet",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer / Basic auth headers or error messages
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}"), r"\1 ***"),
    # Inline sensitive HTTP headers
    (
        re.compile(r"(?i)\b(Authorization|X-API-Key|Cookie|Set-Cookie)\s*:\s*([^\r\n;]+)"),
        r"\1: ***",
    ),
    # PEM private key blocks
    (
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"
            r"[\s\S]*?"
            r"-----END [^-]+-----"
        ),
        REDACTED,
    ),
    # High-confidence cloud / LLM / VCS keys
    (re.compile(r"AQ\.[A-Za-z0-9_-]{20,}"), REDACTED),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), REDACTED),
    (re.compile(r"\bsk-(?:proj-|live-|ant-)?[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), REDACTED),
    # URL / DSN embedded credentials: scheme://user:pass@host
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+):([^/\s@]+)@"), r"\1:***@"),
    # Inline key=value / JSON / dict credential assignments (prefixed keys & quoted spaces)
    (
        re.compile(
            r"(?i)(['\"]?[A-Za-z0-9_.-]*(?:password|passwd|api_key|apikey|secret|"
            r"admin_token|access_token|refresh_token|bearer_token)['\"]?\s*[:=]\s*)"
            r"(?:'[^']*'|\"[^\"]*\"|[^\s'\",;}\]]+)"
        ),
        r"\1***",
    ),
)


def is_sensitive_key(key: str) -> bool:
    """Return True for credential/secret keys while preserving token-count metrics."""
    normalized = key.strip().casefold().replace("-", "_")
    if not normalized:
        return False
    if any(sub in normalized for sub in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    # Match auth tokens (token, admin_token) without redacting prompt_tokens / total_tokens.
    return normalized == "token" or normalized.endswith("_token")


def scrub_secrets(text: str) -> str:
    """Replace inline Bearer tokens, provider API keys, DSN passwords, and secret assignments."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def truncate_text(text: str, limit: int) -> str:
    """Bound string length with an explicit truncation marker."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...(truncated)"


def _sanitize_value(value: Any, *, key: str | None, depth: int) -> Any:
    if key is not None and is_sensitive_key(key):
        return REDACTED
    limit = _FIELD_LIMITS.get(key.casefold(), DEFAULT_STRING_LIMIT) if key else DEFAULT_STRING_LIMIT
    if isinstance(value, str):
        return truncate_text(scrub_secrets(value), limit)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if depth >= _MAX_RECURSION_DEPTH:
        return truncate_text(scrub_secrets(str(value)), limit)
    if isinstance(value, Mapping):
        return {str(k): _sanitize_value(v, key=str(k), depth=depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(item, key=None, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item, key=None, depth=depth + 1) for item in value)
    return truncate_text(scrub_secrets(str(value)), limit)


def redact_and_truncate_processor(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Structlog processor that redacts secrets and truncates oversized fields."""
    for key in list(event_dict.keys()):
        if key in ("ts", "level", "logger"):
            continue
        event_dict[key] = _sanitize_value(event_dict[key], key=key, depth=0)
    return event_dict
