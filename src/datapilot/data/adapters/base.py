"""Read-only warehouse adapter contracts, credential boundary, and error classification."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

import pymysql
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator
from pymysql import err as pymysql_err

from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.security import CredentialCipher

_WORKLOAD_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_CATALOG_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_PURE_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_SHOW_CREATE_FQN_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?\Z")
_SQL_LEXER_RE = re.compile(
    r"(?P<backtick>`(?:``|[^`])*`)"
    r"|(?P<dquote>\"(?:\\.|\"\"|[^\"\\])*\")"
    r"|(?P<squote>'(?:\\.|''|[^'\\])*')"
    r"|(?P<comment>--(?:[ \t\f\v][^\r\n]*|(?=\r|\n|$))|#[^\r\n]*|/\*(?!\!).*?\*/)",
    re.DOTALL,
)
_LEADING_KEYWORD_RE = re.compile(r"^[\s(]*([A-Za-z_]+)")
_OUTFILE_RE = re.compile(r"\bINTO\s+(?:OUTFILE|DUMPFILE)\b", re.IGNORECASE)
_WITH_TOKEN_RE = re.compile(r"[(),]|[A-Za-z_][A-Za-z0-9_]*")
_READ_ONLY_LEADING_KEYWORDS = frozenset({"SELECT", "WITH"})

_FAIL_CLOSED_ERRNOS = frozenset({1044, 1045, 1142, 1143, 1290, 1792})
_LOCK_ERRNOS = frozenset({1205, 1213})
_CONNECT_ERRNOS = frozenset({2002, 2003})
_TRANSIENT_ERRNOS = frozenset({1040, 1205, 1213, 1226, 2002, 2003, 2006, 2013, 2055})
_TIMEOUT_ERRNOS = frozenset({1317, 1969, 3024})

_READ_ONLY_MARKERS = ("read-only", "read only transaction", "cannot execute statement in a read")
_ACCESS_DENIED_MARKERS = ("access denied", "permission denied", "command denied")
_LOCK_MARKERS = ("lock wait", "deadlock")
_TRANSIENT_MARKERS = (
    "too many connections",
    "rate limit",
    "throttl",
    "server has gone away",
    "lost connection",
    "connection refused",
    "connection reset",
    "temporarily unavailable",
)
_TIMEOUT_MARKERS = (
    "query timeout",
    "execution time exceeded",
    "statement execution time",
    "timed out",
    "timeout exceeded",
)
_MEMORY_LIMIT_MARKERS = ("memory limit exceeded", "mem_limit", "exceeded memory")


def _strip_non_empty(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


class WarehouseConnectionConfig(BaseModel):
    """Immutable read-only warehouse connection config storing only encrypted passwords."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str
    port: int = Field(ge=1, le=65535)
    user: str
    encrypted_password: str = Field(min_length=1, repr=False)
    database: str
    connect_timeout_sec: int = Field(default=10, ge=1)
    query_timeout_sec: int = Field(default=30, ge=1)
    exec_mem_limit_bytes: int = Field(default=2_147_483_648, ge=1)
    workload_group: str | None = None
    max_partitions: int = Field(default=90, ge=1)
    max_full_scan_rows: int = Field(default=500_000, ge=1)
    forbidden_catalogs: frozenset[str] = frozenset({"mysql_catalog"})

    @field_validator("host", "user", "database", "encrypted_password")
    @classmethod
    def _validate_required_strings(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, str(info.field_name))

    @field_validator("workload_group")
    @classmethod
    def _validate_workload_group(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _WORKLOAD_GROUP_RE.match(cleaned):
            raise ValueError(f"Invalid workload_group identifier: {value!r}")
        return cleaned

    @field_validator("forbidden_catalogs")
    @classmethod
    def _normalize_forbidden_catalogs(cls, value: frozenset[str]) -> frozenset[str]:
        normalized: set[str] = set()
        for item in value:
            cleaned = item.strip().lower()
            if not _CATALOG_IDENT_RE.match(cleaned):
                raise ValueError(f"Invalid catalog identifier: {item!r}")
            normalized.add(cleaned)
        return frozenset(normalized)

    @field_serializer("encrypted_password")
    def _redact_serialized_password(self, _value: str) -> str:
        return "***"

    def __repr__(self) -> str:
        return (
            f"WarehouseConnectionConfig(host={self.host!r}, port={self.port}, "
            f"user={self.user!r}, database={self.database!r}, encrypted_password='***')"
        )

    __str__ = __repr__


class CostCheckResult(BaseModel):
    """Structured result of engine-native EXPLAIN pre-execution cost inspection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed: bool
    dialect: str
    summary: str
    estimated_rows: int | None = None
    hit_partitions: int | None = None
    total_partitions: int | None = None


class RawQueryResult(BaseModel):
    """Bounded tabular output returned by a read-only warehouse adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    columns: tuple[str, ...]
    rows: list[dict[str, Any]]
    truncated: bool = False
    elapsed_ms: float = Field(default=0.0, ge=0.0)


@runtime_checkable
class WarehouseAdapter(Protocol):
    """Pluggable read-only warehouse adapter contract."""

    @property
    def dialect(self) -> str: ...

    async def ping(self) -> bool: ...

    async def check_cost(self, sql: str) -> CostCheckResult: ...

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult: ...

    async def show_create_table(self, table_fqn: str) -> str: ...


def redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Replace any known plaintext or ciphertext secret substrings with '***'."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _replace_sql_token(match: re.Match[str]) -> str:
    backtick = match.group("backtick")
    if backtick is not None:
        return backtick if _PURE_IDENT_RE.match(backtick[1:-1]) else " _id_ "
    dquote = match.group("dquote")
    if dquote is not None:
        return dquote if _PURE_IDENT_RE.match(dquote[1:-1]) else " _id_ "
    return " "


def strip_sql_literals_and_comments(sql: str) -> str:
    """Atomically tokenize quotes, backticks, and non-executable comments for lexical checks."""
    return _SQL_LEXER_RE.sub(_replace_sql_token, sql)


def _skip_balanced_parens(tokens: list[str], start: int) -> int | None:
    if start >= len(tokens) or tokens[start] != "(":
        return None
    depth = 0
    for idx in range(start, len(tokens)):
        if tokens[idx] == "(":
            depth += 1
        elif tokens[idx] == ")":
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _validate_with_tokens(tokens: list[str], *, dialect: str) -> None:
    idx = 0
    while idx < len(tokens) and tokens[idx] == "(":
        idx += 1
    if idx >= len(tokens) or tokens[idx].upper() != "WITH":
        return
    idx += 1
    if idx < len(tokens) and tokens[idx].upper() == "RECURSIVE":
        idx += 1

    saw_cte = False
    while idx < len(tokens):
        if tokens[idx] in ("(", ")", ","):
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "Malformed CTE header is rejected on read-only adapters.",
                details={"dialect": dialect},
            )
        idx += 1
        if idx < len(tokens) and tokens[idx] == "(":
            after_cols = _skip_balanced_parens(tokens, idx)
            if after_cols is None:
                raise FailClosedError(
                    "READ_ONLY_VIOLATION",
                    "Unclosed CTE column list is rejected on read-only adapters.",
                    details={"dialect": dialect},
                )
            idx = after_cols
        if idx >= len(tokens) or tokens[idx].upper() != "AS":
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "Malformed CTE definition is rejected on read-only adapters.",
                details={"dialect": dialect},
            )
        idx += 1
        if idx < len(tokens) and tokens[idx].upper() == "NOT":
            idx += 1
        if idx < len(tokens) and tokens[idx].upper() == "MATERIALIZED":
            idx += 1
        body_end = _skip_balanced_parens(tokens, idx)
        if body_end is None:
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "Unclosed CTE body is rejected on read-only adapters.",
                details={"dialect": dialect},
            )
        inner_tokens = tokens[idx + 1 : body_end - 1]
        body_pos = 0
        while body_pos < len(inner_tokens) and inner_tokens[body_pos] == "(":
            body_pos += 1
        body_verb = inner_tokens[body_pos].upper() if body_pos < len(inner_tokens) else ""
        if body_verb == "WITH":
            _validate_with_tokens(inner_tokens[body_pos:], dialect=dialect)
        elif body_verb != "SELECT":
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "CTE body must be a read-only SELECT/WITH query.",
                details={"dialect": dialect},
            )
        saw_cte = True
        idx = body_end
        if idx < len(tokens) and tokens[idx] == ",":
            idx += 1
            continue
        break

    while idx < len(tokens) and tokens[idx] == "(":
        idx += 1
    main_verb = tokens[idx].upper() if idx < len(tokens) else ""
    if not saw_cte or main_verb != "SELECT":
        raise FailClosedError(
            "READ_ONLY_VIOLATION",
            "CTE statements must execute a read-only SELECT main query.",
            details={"dialect": dialect},
        )


def _extract_errno_and_message(exc: BaseException) -> tuple[int | None, str]:
    if len(exc.args) >= 2 and isinstance(exc.args[0], int):
        return exc.args[0], str(exc.args[1])
    if exc.args:
        return None, str(exc.args[0])
    return None, type(exc).__name__


def _extract_create_table_ddl(row: Any) -> str:
    if isinstance(row, Mapping):
        for key, value in row.items():
            if str(key).strip().lower() in ("create table", "create view") and value is not None:
                return str(value)
        values = list(row.values())
        if len(values) >= 2 and values[1] is not None:
            return str(values[1])
        return ""
    if isinstance(row, (tuple, list)) and len(row) >= 2 and row[1] is not None:
        return str(row[1])
    return ""


def map_warehouse_error(
    exc: BaseException,
    *,
    dialect: str,
    secrets: Sequence[str] = (),
) -> DataPilotError:
    """Classify PyMySQL and transport exceptions into three-tier DataPilot errors safely."""
    if isinstance(exc, DataPilotError):
        return exc

    errno, raw_message = _extract_errno_and_message(exc)
    safe_message = redact_secrets(raw_message, secrets).strip() or type(exc).__name__
    lowered = safe_message.lower()
    details: dict[str, Any] = {"dialect": dialect}
    if errno is not None:
        details["errno"] = errno

    if errno in (1290, 1792) or any(marker in lowered for marker in _READ_ONLY_MARKERS):
        return FailClosedError("READ_ONLY_VIOLATION", safe_message, details=details)
    if errno in _FAIL_CLOSED_ERRNOS or any(marker in lowered for marker in _ACCESS_DENIED_MARKERS):
        return FailClosedError("WAREHOUSE_ACCESS_DENIED", safe_message, details=details)

    if errno in _LOCK_ERRNOS or any(marker in lowered for marker in _LOCK_MARKERS):
        return RetryableTransientError("WAREHOUSE_TRANSIENT_ERROR", safe_message, details=details)

    if errno in _CONNECT_ERRNOS:
        return RetryableTransientError("WAREHOUSE_TRANSIENT_ERROR", safe_message, details=details)

    if (
        isinstance(exc, TimeoutError)
        or errno in _TIMEOUT_ERRNOS
        or any(marker in lowered for marker in _TIMEOUT_MARKERS)
    ):
        return RecoverableToolError("WAREHOUSE_QUERY_TIMEOUT", safe_message, details=details)

    if (
        errno in _TRANSIENT_ERRNOS
        or isinstance(exc, (pymysql_err.InterfaceError, ConnectionError, OSError))
        or any(marker in lowered for marker in _TRANSIENT_MARKERS)
    ):
        return RetryableTransientError("WAREHOUSE_TRANSIENT_ERROR", safe_message, details=details)

    if any(marker in lowered for marker in _MEMORY_LIMIT_MARKERS):
        return RecoverableToolError("WAREHOUSE_MEMORY_LIMIT", safe_message, details=details)

    if isinstance(
        exc,
        (pymysql_err.ProgrammingError, pymysql_err.DataError, pymysql_err.NotSupportedError),
    ):
        return RecoverableToolError("WAREHOUSE_QUERY_ERROR", safe_message, details=details)

    return RecoverableToolError("WAREHOUSE_EXECUTION_ERROR", safe_message, details=details)


class BaseWarehouseAdapter:
    """Shared PyMySQL lifecycle with decrypt-on-connect isolation and guaranteed cleanup."""

    dialect: str = ""

    def __init__(
        self,
        config: WarehouseConnectionConfig,
        cipher: CredentialCipher,
        *,
        connect_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._config = config
        self._cipher = cipher
        self._connect_fn: Callable[..., Any] = connect_fn or pymysql.connect

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(dialect={self.dialect!r}, host={self._config.host!r}, "
            f"port={self._config.port}, database={self._config.database!r})"
        )

    __str__ = __repr__

    def _session_init_statements(self) -> tuple[str, ...]:
        return ()

    def _validate_sql_pre_execution(self, sql: str) -> str:
        cleaned = sql.strip()
        if not cleaned:
            raise RecoverableToolError("EMPTY_SQL", "SQL statement must be non-empty.")

        stripped = strip_sql_literals_and_comments(cleaned)
        if "/*!" in stripped:
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "Version-conditional executable comments are forbidden on read-only adapters.",
                details={"dialect": self.dialect},
            )
        without_trailing_semi = stripped.rstrip()
        if without_trailing_semi.endswith(";"):
            without_trailing_semi = without_trailing_semi[:-1]
        if ";" in without_trailing_semi:
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "Multi-statement SQL is forbidden on read-only adapters.",
                details={"dialect": self.dialect},
            )

        if _OUTFILE_RE.search(stripped):
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                "File export clauses (INTO OUTFILE / DUMPFILE) are forbidden.",
                details={"dialect": self.dialect},
            )
        keyword_match = _LEADING_KEYWORD_RE.match(stripped)
        leading_verb = keyword_match.group(1).upper() if keyword_match else ""
        if leading_verb not in _READ_ONLY_LEADING_KEYWORDS:
            raise FailClosedError(
                "READ_ONLY_VIOLATION",
                f"Statement '{leading_verb or '<unknown>'}' is forbidden; "
                "only read-only SELECT/WITH queries are allowed.",
                details={"dialect": self.dialect},
            )
        if leading_verb == "WITH":
            _validate_with_tokens(_WITH_TOKEN_RE.findall(stripped), dialect=self.dialect)
        return cleaned

    def _open_connection(self) -> Any:
        mapped_error: DataPilotError | None = None
        password = self._cipher.decrypt(self._config.encrypted_password)
        try:
            return self._connect_fn(
                host=self._config.host,
                port=self._config.port,
                user=self._config.user,
                password=password,
                database=self._config.database,
                connect_timeout=self._config.connect_timeout_sec,
                read_timeout=self._config.query_timeout_sec,
                write_timeout=self._config.query_timeout_sec,
                charset="utf8mb4",
                autocommit=True,
            )
        except DataPilotError:
            raise
        except Exception as exc:
            mapped_error = map_warehouse_error(
                exc,
                dialect=self.dialect,
                secrets=(password, self._config.encrypted_password),
            )
        finally:
            password = ""
        raise mapped_error

    def _run_with_cursor[T](self, work: Callable[[Any], T]) -> T:
        conn = self._open_connection()
        cursor: Any | None = None
        try:
            cursor = conn.cursor()
            for stmt in self._session_init_statements():
                cursor.execute(stmt)
            return work(cursor)
        except DataPilotError:
            raise
        except Exception as exc:
            mapped = map_warehouse_error(
                exc,
                dialect=self.dialect,
                secrets=(self._config.encrypted_password,),
            )
            raise mapped from None
        finally:
            try:
                if cursor is not None:
                    cursor.close()
            finally:
                conn.close()

    def _ping_sync(self) -> bool:
        def _run(cursor: Any) -> bool:
            cursor.execute("SELECT 1")
            cursor.fetchone()
            return True

        try:
            return self._run_with_cursor(_run)
        except (RetryableTransientError, RecoverableToolError):
            return False

    async def ping(self) -> bool:
        return await asyncio.to_thread(self._ping_sync)

    def _execute_query_sync(self, sql: str, max_rows: int) -> RawQueryResult:
        def _run(cursor: Any) -> RawQueryResult:
            started = time.perf_counter()
            cursor.execute(sql)
            fetched = cursor.fetchmany(max_rows + 1)
            if len(fetched) > max_rows:
                raise RecoverableToolError(
                    "MAX_ROWS_EXCEEDED",
                    f"Query exceeded max_rows limit ({max_rows}); add LIMIT or aggregate in SQL.",
                    details={"dialect": self.dialect, "max_rows": max_rows},
                )
            columns = tuple(str(col[0]) for col in (cursor.description or ()))
            rows: list[dict[str, Any]] = []
            for item in fetched:
                if isinstance(item, Mapping):
                    rows.append(dict(item))
                else:
                    rows.append(dict(zip(columns, item, strict=False)))
            if not columns and rows:
                columns = tuple(rows[0].keys())
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return RawQueryResult(
                columns=columns,
                rows=rows,
                truncated=False,
                elapsed_ms=elapsed_ms,
            )

        return self._run_with_cursor(_run)

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        if max_rows < 1:
            raise ValueError("max_rows must be >= 1.")
        clean_sql = self._validate_sql_pre_execution(sql)
        return await asyncio.to_thread(self._execute_query_sync, clean_sql, max_rows)

    def _validate_show_create_table_fqn(self, table_fqn: str) -> str:
        cleaned = table_fqn.strip(" \t")
        parts = cleaned.split(".")
        if (
            len(parts) >= 2
            and all(_PURE_IDENT_RE.fullmatch(part) for part in parts)
            and parts[0].lower() in self._config.forbidden_catalogs
        ):
            catalog = parts[0].lower()
            raise FailClosedError(
                "FORBIDDEN_CATALOG_ACCESS",
                f"Access to forbidden external catalog '{catalog}' is blocked.",
                details={"dialect": self.dialect, "catalog": catalog},
            )
        if not _SHOW_CREATE_FQN_RE.fullmatch(cleaned):
            raise FailClosedError(
                "INVALID_TABLE_IDENTIFIER",
                f"Invalid table identifier for SHOW CREATE TABLE: {table_fqn!r}.",
                details={"dialect": self.dialect},
            )
        return ".".join(f"`{part}`" for part in parts)

    def _show_create_table_sync(self, quoted_fqn: str, raw_fqn: str) -> str:
        def _run(cursor: Any) -> str:
            cursor.execute(f"SHOW CREATE TABLE {quoted_fqn}")
            fetched = cursor.fetchmany(2)
            ddl = _extract_create_table_ddl(fetched[0]) if fetched else ""
            if not ddl.strip():
                raise RecoverableToolError(
                    "SHOW_CREATE_TABLE_EMPTY",
                    f"SHOW CREATE TABLE returned no DDL for '{raw_fqn}'.",
                    details={"dialect": self.dialect, "table_fqn": raw_fqn},
                )
            return ddl

        return self._run_with_cursor(_run)

    async def show_create_table(self, table_fqn: str) -> str:
        """Fetch table DDL via strictly identifier-validated SHOW CREATE TABLE."""
        quoted_fqn = self._validate_show_create_table_fqn(table_fqn)
        return await asyncio.to_thread(self._show_create_table_sync, quoted_fqn, table_fqn.strip())
