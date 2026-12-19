"""Frozen Pydantic v2 contracts and deterministic cache-key helpers for SQL AST guardrails."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from datapilot.core.contracts import Additivity
from datapilot.core.security import NonEmptyId, RowFilter, SqlIdent, UserContext

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE_FQN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")


def _check_table_fqn(value: str) -> str:
    normalized = value.strip().lower()
    if not _TABLE_FQN_RE.match(normalized):
        raise ValueError(f"Invalid table identifier: {value!r}")
    return normalized


def _check_ident(value: str) -> str:
    normalized = value.strip().lower()
    if not _IDENT_RE.match(normalized):
        raise ValueError(f"Invalid SQL identifier: {value!r}")
    return normalized


TableFqn = Annotated[str, AfterValidator(_check_table_fqn)]


class TableGuardrailSpec(BaseModel):
    """Per-table semantic guardrail metadata supplied externally by the semantic layer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_fqn: TableFqn
    table_role: Literal["fact", "dimension"]
    primary_key: tuple[SqlIdent, ...] = ()
    partition_column: SqlIdent | None = None
    partition_format: Literal["date", "int_yyyymmdd"] = "date"
    max_partition_span_days: int | None = Field(default=90, ge=1)
    column_additivity: dict[str, Additivity] = Field(default_factory=dict)
    time_columns: frozenset[SqlIdent] = frozenset()
    required_filters: tuple[RowFilter, ...] = ()

    @field_validator("primary_key")
    @classmethod
    def _validate_unique_pk(cls, value: tuple[SqlIdent, ...]) -> tuple[SqlIdent, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate column names are not allowed in primary_key.")
        return value

    @field_validator("column_additivity")
    @classmethod
    def _normalize_column_additivity(cls, value: dict[str, Additivity]) -> dict[str, Additivity]:
        normalized: dict[str, Additivity] = {}
        for raw_col, additivity in value.items():
            col = _check_ident(raw_col)
            if col in normalized:
                raise ValueError(f"Duplicate additivity column after normalization: {col!r}")
            normalized[col] = additivity
        return normalized


class GuardrailContext(BaseModel):
    """Engine-agnostic execution context for SQL AST validation and RLS rewriting."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dialect: SqlIdent
    user_context: UserContext
    visible_tables: frozenset[TableFqn]
    table_specs: dict[str, TableGuardrailSpec] = Field(default_factory=dict)
    forbidden_catalogs: frozenset[SqlIdent] = frozenset({"mysql_catalog"})
    semantic_version: NonEmptyId = "v0"

    @field_validator("table_specs")
    @classmethod
    def _normalize_table_specs(
        cls, value: dict[str, TableGuardrailSpec]
    ) -> dict[str, TableGuardrailSpec]:
        normalized: dict[str, TableGuardrailSpec] = {}
        for raw_name, spec in value.items():
            key = _check_table_fqn(raw_name)
            if key in normalized:
                raise ValueError(f"Duplicate table spec after normalization: {key!r}")
            normalized[key] = spec
        return normalized


class GuardrailResult(BaseModel):
    """Validated and RLS-rewritten SQL output produced by the AST guardrail engine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    safe_sql: NonEmptyId
    referenced_tables: tuple[str, ...]
    rewritten_rls: bool
    cache_key: NonEmptyId


class SqlCacheEntry(BaseModel):
    """Policy- and version-bound SQL cache entry (stores SQL text only, never result rows)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cache_key: NonEmptyId
    sql: NonEmptyId
    dialect: SqlIdent
    rls_policy_hash: NonEmptyId
    semantic_version: NonEmptyId


def build_sql_cache_key(normalized_sql: str, rls_policy_hash: str, semantic_version: str) -> str:
    """Compute a deterministic SHA-256 key bound to SQL, RLS hash, and semantic version."""
    parts = [normalized_sql.strip(), rls_policy_hash.strip(), semantic_version.strip()]
    if not all(parts):
        raise ValueError("normalized_sql, rls_policy_hash, and semantic_version must be non-empty.")
    raw = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
