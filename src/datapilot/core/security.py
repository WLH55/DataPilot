"""Minimal security settings, MultiFernet credential encryption, and access contracts."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Annotated, Literal

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from datapilot.core.errors import FailClosedError

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE_FQN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")
type FilterScalar = str | int | bool


def _check_ident(value: str) -> str:
    normalized = value.strip().lower()
    if not _IDENT_RE.match(normalized):
        raise ValueError(f"Invalid SQL identifier: {value!r}")
    return normalized


def _check_non_empty(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Identifier must be non-empty.")
    return cleaned


SqlIdent = Annotated[str, AfterValidator(_check_ident)]
NonEmptyId = Annotated[str, AfterValidator(_check_non_empty)]


def _build_fernets(keys: Sequence[str | bytes]) -> tuple[Fernet, ...]:
    cleaned = [k.strip() if isinstance(k, str) else k for k in keys]
    cleaned = [k for k in cleaned if k]
    if not cleaned:
        raise ValueError("At least one Fernet secret key is required.")
    try:
        return tuple(Fernet(k.encode("ascii") if isinstance(k, str) else k) for k in cleaned)
    except (UnicodeEncodeError, ValueError) as exc:
        raise ValueError("Invalid Fernet secret key format.") from exc


class CoreSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DATAPILOT_", extra="ignore", frozen=True)

    app_env: Literal["dev", "test", "staging", "prod"] = "dev"
    secret_keys: SecretStr

    @field_validator("secret_keys")
    @classmethod
    def _validate_secret_keys(cls, value: SecretStr) -> SecretStr:
        _build_fernets(value.get_secret_value().split(","))
        return value

    def build_cipher(self) -> CredentialCipher:
        return CredentialCipher.from_secret_keys(self.secret_keys.get_secret_value())


class CredentialCipher:
    def __init__(self, keys: Sequence[str | bytes]) -> None:
        try:
            fernets = _build_fernets(keys)
        except ValueError as exc:
            raise FailClosedError("INVALID_SECRET_KEY", str(exc)) from exc
        self._key_count = len(fernets)
        self._multi = MultiFernet(fernets)

    @classmethod
    def from_secret_keys(cls, raw_keys: str) -> CredentialCipher:
        return cls(raw_keys.split(","))

    def encrypt(self, plaintext: str) -> str:
        return self._multi.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._multi.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeEncodeError) as exc:
            raise FailClosedError(
                "CREDENTIAL_DECRYPT_FAILED", "Unable to decrypt stored credential."
            ) from exc

    def __repr__(self) -> str:
        return f"CredentialCipher(keys={self._key_count})"

    __str__ = __repr__


class RowFilter(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column: SqlIdent
    op: Literal["eq", "in"]
    values: tuple[FilterScalar, ...]

    @model_validator(mode="after")
    def _normalize_values(self) -> RowFilter:
        if self.op == "eq" and len(self.values) != 1:
            raise ValueError("'eq' row filter requires exactly one value.")
        if self.op == "in" and not self.values:
            raise ValueError("'in' row filter requires at least one value.")
        if self.op == "in":
            deduped = {(type(v).__name__, v): v for v in self.values}
            ordered = tuple(
                deduped[k] for k in sorted(deduped, key=lambda item: (item[0], str(item[1])))
            )
            object.__setattr__(self, "values", ordered)
        return self


class TableGrant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_columns: frozenset[SqlIdent] = Field(min_length=1)
    pii_columns: frozenset[SqlIdent] = frozenset()
    row_filters: tuple[RowFilter, ...] = ()


class UserContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: NonEmptyId
    dept_id: NonEmptyId
    roles: frozenset[str] = frozenset()
    table_grants: dict[str, TableGrant] = Field(default_factory=dict)

    @field_validator("table_grants")
    @classmethod
    def _normalize_table_grants(cls, value: dict[str, TableGrant]) -> dict[str, TableGrant]:
        normalized: dict[str, TableGrant] = {}
        for raw_name, grant in value.items():
            table_key = raw_name.strip().lower()
            if not _TABLE_FQN_RE.match(table_key):
                raise ValueError(f"Invalid table identifier: {raw_name!r}")
            if table_key in normalized:
                raise ValueError(f"Duplicate table grant after normalization: {table_key!r}")
            normalized[table_key] = grant
        return normalized

    def get_table_grant(self, table_fqn: str) -> TableGrant | None:
        return self.table_grants.get(table_fqn.strip().lower())

    def require_table_grant(self, table_fqn: str) -> TableGrant:
        grant = self.get_table_grant(table_fqn)
        if grant is None:
            raise FailClosedError("TABLE_ACCESS_DENIED", f"Unauthorized table '{table_fqn}'.")
        return grant

    @property
    def rls_policy_hash(self) -> str:
        canonical = [
            [
                table,
                sorted(grant.allowed_columns),
                sorted(grant.pii_columns),
                sorted(
                    {
                        (rf.column, rf.op, tuple((type(v).__name__, v) for v in rf.values))
                        for rf in grant.row_filters
                    },
                    key=lambda item: (item[0], item[1], tuple((t, str(v)) for t, v in item[2])),
                ),
            ]
            for table, grant in sorted(self.table_grants.items())
        ]
        raw = json.dumps(canonical, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
