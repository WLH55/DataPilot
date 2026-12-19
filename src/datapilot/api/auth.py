"""Scrypt password hashing, cookie-only opaque session tokens, AuthProvider, and CSRF guard."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from typing import Protocol, runtime_checkable

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from datapilot.api.config import ApiSettings, normalize_origin
from datapilot.api.rbac import UserRecord, UserStatus

_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_SCRYPT_SCHEME = "scrypt"
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_MIN_PASSWORD_LEN = 8
_MAX_PASSWORD_LEN = 128
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def normalize_email(email: str) -> str:
    """Trim, lowercase, and validate basic email syntax without whitespace or control chars."""
    if not isinstance(email, str):
        raise ValueError("Email must be a string.")
    cleaned = email.strip().lower()
    if not cleaned or len(cleaned) > 254:
        raise ValueError("Email must be between 1 and 254 characters.")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("Email must not contain whitespace or control characters.")
    if not _EMAIL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid email address: {email!r}")
    local_part = cleaned.split("@", 1)[0]
    if local_part.startswith(".") or local_part.endswith(".") or ".." in local_part:
        raise ValueError(f"Invalid email local part: {email!r}")
    return cleaned


def hash_password(password: str) -> str:
    """Hash a password with per-user 16-byte random salt using stdlib hashlib.scrypt."""
    if not isinstance(password, str):
        raise ValueError("Password must be a string.")
    if len(password) < _MIN_PASSWORD_LEN or len(password) > _MAX_PASSWORD_LEN:
        raise ValueError(
            f"Password length must be between {_MIN_PASSWORD_LEN} and {_MAX_PASSWORD_LEN} chars."
        )
    salt = os.urandom(_SCRYPT_SALT_BYTES)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"{_SCRYPT_SCHEME}${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt digest in constant time with DoS length guard."""
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    if not password or len(password) > _MAX_PASSWORD_LEN:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != _SCRYPT_SCHEME:
        return False
    try:
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    if (
        n_val < 2
        or (n_val & (n_val - 1)) != 0
        or r_val < 1
        or p_val < 1
        or not salt
        or not expected
        or 128 * n_val * r_val * p_val > _SCRYPT_MAXMEM
    ):
        return False
    try:
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n_val,
            r=r_val,
            p=p_val,
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except ValueError:
        return False
    return hmac.compare_digest(derived, expected)


def generate_session_token() -> str:
    """Generate a high-entropy opaque session token (never stored raw in PostgreSQL)."""
    return secrets.token_urlsafe(32)


def hash_session_token(raw_token: str) -> str:
    """Compute the SHA-256 hex digest stored as the primary key in user_sessions."""
    cleaned = raw_token.strip()
    if not cleaned:
        raise ValueError("Session token must be non-empty.")
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


class AuthenticatedIdentity(BaseModel):
    """Immutable identity returned by an AuthProvider after credential verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str
    email: str
    display_name: str
    status: UserStatus
    is_admin: bool
    dept_id: str = ""


@runtime_checkable
class UserCredentialStore(Protocol):
    """Minimal credential lookup contract decoupling AuthProvider from storage internals."""

    async def get_user_credentials_by_email(self, email: str) -> tuple[UserRecord, str] | None: ...


@runtime_checkable
class AuthProvider(Protocol):
    """Extensible authentication provider protocol (local scrypt today, SSO/OIDC later)."""

    async def authenticate(self, email: str, password: str) -> AuthenticatedIdentity | None: ...


class LocalPasswordAuthProvider:
    """Local email + scrypt password AuthProvider backed by WorkbenchStore."""

    def __init__(self, store: UserCredentialStore) -> None:
        self._store = store

    async def authenticate(self, email: str, password: str) -> AuthenticatedIdentity | None:
        try:
            normalized = normalize_email(email)
        except ValueError:
            return None
        record = await self._store.get_user_credentials_by_email(normalized)
        if record is None:
            return None
        user, stored_hash = record
        if not verify_password(password, stored_hash):
            return None
        return AuthenticatedIdentity(
            user_id=user.id,
            email=user.email,
            display_name=user.display_name,
            status=user.status,
            is_admin=user.is_admin,
            dept_id=user.dept_id,
        )


def set_session_cookie(response: Response, raw_token: str, settings: ApiSettings) -> None:
    """Attach an HttpOnly, SameSite=Lax session cookie (Secure in staging/prod)."""
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )


def clear_session_cookie(response: Response, settings: ApiSettings) -> None:
    """Expire and remove the HttpOnly session cookie immediately."""
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )


def verify_csrf(request: Request, settings: ApiSettings) -> None:
    """Enforce custom header + Origin allowlist CSRF protection on mutating HTTP methods."""
    if request.method.upper() not in _MUTATING_METHODS:
        return

    header_value = request.headers.get(settings.csrf_header_name)
    if header_value is None or not hmac.compare_digest(
        header_value.strip(), settings.csrf_header_value
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "CSRF_VALIDATION_FAILED",
                "message": f"Missing or invalid CSRF header '{settings.csrf_header_name}'.",
            },
        )

    raw_origin = request.headers.get("origin")
    if raw_origin is None:
        return

    normalized_origin = normalize_origin(raw_origin)
    allowed: set[str] = set()
    for configured in settings.allowed_origins:
        norm_cfg = normalize_origin(configured)
        if norm_cfg is not None:
            allowed.add(norm_cfg)

    host = (request.headers.get("host") or request.url.netloc or "").strip()
    scheme = (request.url.scheme or "").strip().lower()
    if scheme and host:
        self_origin = normalize_origin(f"{scheme}://{host}")
        if self_origin is not None:
            allowed.add(self_origin)

    if normalized_origin is None or normalized_origin not in allowed:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "CSRF_VALIDATION_FAILED",
                "message": "Request Origin header is not permitted.",
            },
        )


__all__ = [
    "AuthProvider",
    "AuthenticatedIdentity",
    "LocalPasswordAuthProvider",
    "UserCredentialStore",
    "clear_session_cookie",
    "generate_session_token",
    "hash_password",
    "hash_session_token",
    "normalize_email",
    "set_session_cookie",
    "verify_csrf",
    "verify_password",
]
