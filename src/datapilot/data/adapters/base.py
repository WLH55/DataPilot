"""Base abstractions, safety validators, and metadata models for warehouse adapters."""

from __future__ import annotations

import asyncio
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

import pymysql
import pymysql.cursors
import sqlglot
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlglot import exp
from sqlglot.errors import SqlglotError

WarehouseEngine = Literal["doris", "mysql"]
KeyModel = Literal["UNIQUE_KEY", "AGGREGATE_KEY", "DUPLICATE_KEY", "PRIMARY_KEY", "NONE"]
ConnectionFactory = Callable[..., Any]
MAX_FETCH_ROWS_HARD_CAP = 100_001

_T = TypeVar("_T")
_WORKLOAD_GROUP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FORBIDDEN_IDENT_CHARS = frozenset(".`;'\"\\()\x00")
_ALLOWED_VIEW_ROOTS = (exp.Select, exp.Union, exp.Subquery)
_FORBIDDEN_VIEW_NODES = (
    exp.Alter,
    exp.Command,
    exp.Create,
    exp.Delete,
    exp.Describe,
    exp.Drop,
    exp.Hint,
    exp.Insert,
    exp.Into,
    exp.Lock,
    exp.Merge,
    exp.Show,
    exp.TruncateTable,
    exp.Update,
)
_DANGEROUS_VIEW_FUNCS = frozenset(
    {
        "benchmark",
        "get_lock",
        "is_free_lock",
        "is_used_lock",
        "load_file",
        "pg_read_file",
        "pg_sleep",
        "release_lock",
        "sleep",
        "sys_eval",
        "sys_exec",
    }
)


class DatasourceOptions(BaseModel):
    """Per-datasource read-only execution limits and concurrency guards."""

    model_config = ConfigDict(extra="forbid")

    query_timeout_sec: int | None = Field(default=None, ge=1, le=600)
    exec_mem_limit: int = Field(default=2_147_483_648, ge=67_108_864)
    workload_group: str | None = None
    connect_timeout_sec: int = Field(default=10, ge=1, le=60)
    max_concurrency: int = Field(default=3, ge=1, le=16)

    @field_validator("workload_group")
    @classmethod
    def _validate_workload_group(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _WORKLOAD_GROUP_RE.match(cleaned):
            raise ValueError(f"非法 workload_group 名称: {value!r}")
        return cleaned


@dataclass(frozen=True, slots=True)
class DatasourceConnectionConfig:
    """In-memory connection parameters for a read-only warehouse adapter."""

    engine: WarehouseEngine
    host: str
    port: int
    database_name: str
    username: str
    password: str = field(repr=False)
    options: DatasourceOptions = field(default_factory=DatasourceOptions)


@dataclass(frozen=True, slots=True)
class PhysicalColumnInfo:
    """Machine-probed physical column metadata from warehouse introspection."""

    column_name: str
    data_type: str
    raw_type: str
    is_nullable: bool
    is_key: bool
    db_comment: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSONB snapshot representation."""
        return {
            "column_name": self.column_name,
            "data_type": self.data_type,
            "raw_type": self.raw_type,
            "is_nullable": self.is_nullable,
            "is_key": self.is_key,
            "db_comment": self.db_comment,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PhysicalColumnInfo:
        """Deserialize from a persisted JSONB snapshot entry."""
        return cls(
            column_name=str(raw["column_name"]),
            data_type=str(raw["data_type"]),
            raw_type=str(raw["raw_type"]),
            is_nullable=bool(raw["is_nullable"]),
            is_key=bool(raw["is_key"]),
            db_comment=str(raw.get("db_comment", "")),
        )


@dataclass(frozen=True, slots=True)
class PhysicalTableSchema:
    """Machine-probed physical table schema returned by a WarehouseAdapter."""

    database_name: str
    table_name: str
    comment: str
    columns: tuple[PhysicalColumnInfo, ...]
    key_model: KeyModel
    key_columns: tuple[str, ...]
    partition_column: str | None


@dataclass(frozen=True, slots=True)
class CostCheckConfig:
    """Configurable engine-level EXPLAIN cost thresholds (Gate 2.5)."""

    max_partitions: int = 366
    max_mysql_full_scan_rows: int = 100_000


@dataclass(frozen=True, slots=True)
class CostCheckResult:
    """Structured outcome of WarehouseAdapter.check_cost()."""

    passed: bool
    reason: str | None = None
    max_hit_partitions: int | None = None
    scanned_rows_estimate: int | None = None
    raw_plan: str = ""


def validate_sql_identifier(value: str, label: str = "identifier") -> str:
    """Validate a single SQL schema/table/column identifier without dots or quotes."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} 不能为空")
    if any(ch.isspace() or ch in _FORBIDDEN_IDENT_CHARS for ch in cleaned):
        raise ValueError(f"非法 {label}: {value!r}")
    if "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise ValueError(f"非法 {label}: {value!r}")
    return cleaned


def quote_backtick(value: str, label: str = "identifier") -> str:
    """Validate and backtick-quote a single MySQL/Doris identifier."""
    return f"`{validate_sql_identifier(value, label)}`"


def escape_like_prefix(prefix: str) -> str:
    """Escape SQL LIKE wildcards so prefixes such as 'ads_' match literally."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_table_filter(
    *,
    tables: Sequence[str] | None = None,
    prefixes: Sequence[str] | None = None,
    all_tables: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Require explicit table names or prefixes unless all_tables=True."""
    clean_tables: list[str] = []
    seen_tables: set[str] = set()
    for item in tables or ():
        name = validate_sql_identifier(item, "table_name")
        if name not in seen_tables:
            seen_tables.add(name)
            clean_tables.append(name)

    clean_prefixes: list[str] = []
    seen_prefixes: set[str] = set()
    for item in prefixes or ():
        pref = item.strip()
        if not pref:
            continue
        if any(ch.isspace() or ch in _FORBIDDEN_IDENT_CHARS for ch in pref):
            raise ValueError(f"非法表名前缀: {item!r}")
        if pref not in seen_prefixes:
            seen_prefixes.add(pref)
            clean_prefixes.append(pref)

    if not clean_tables and not clean_prefixes and not all_tables:
        raise ValueError("同步表结构必须显式指定 tables、prefixes 或设置 all_tables=True")
    return tuple(clean_tables), tuple(clean_prefixes)


def _is_dash_comment_start(sql: str, index: int, *, require_space: bool = True) -> bool:
    """Return True if '--' at index starts a line comment under MySQL or ANSI rules."""
    n = len(sql)
    if index + 1 >= n or sql[index] != "-" or sql[index + 1] != "-":
        return False
    if not require_space or index + 2 >= n:
        return True
    nxt = sql[index + 2]
    return nxt.isspace() or ord(nxt) < 0x20


def _scan_executable_comment_or_hint(sql: str, *, require_dash_space: bool) -> bool:
    i = 0
    n = len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote is not None:
            if quote in ("'", '"') and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "#" or _is_dash_comment_start(sql, i, require_space=require_dash_space):
            newline = sql.find("\n", i + 1)
            i = n if newline == -1 else newline + 1
            continue
        if ch == "/" and i + 2 < n and sql[i + 1] == "*" and sql[i + 2] in ("!", "+"):
            return True
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        i += 1
    return False


def has_executable_comment_or_hint(sql: str) -> bool:
    """Detect MySQL/Doris executable comments ('/*!') or hints ('/*+') under dual '--' rules."""
    return _scan_executable_comment_or_hint(
        sql, require_dash_space=True
    ) or _scan_executable_comment_or_hint(sql, require_dash_space=False)


def _normalize_percent_s_to_qmark(sql: str) -> str:
    """Replace unquoted PyMySQL '%s' placeholders with '?' for sqlglot parsing."""
    out: list[str] = []
    i = 0
    n = len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote is not None:
            out.append(ch)
            if quote in ("'", '"') and ch == "\\" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#" or _is_dash_comment_start(sql, i):
            newline = sql.find("\n", i)
            end = n if newline == -1 else newline + 1
            out.append(sql[i:end])
            i = end
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            stop = n if end == -1 else end + 2
            out.append(sql[i:stop])
            i = stop
            continue
        if (
            ch == "%"
            and i + 1 < n
            and sql[i + 1] == "s"
            and (i == 0 or sql[i - 1] != "%")
            and (i + 2 == n or not (sql[i + 2].isalnum() or sql[i + 2] == "_"))
        ):
            out.append("?")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _bind_qmark_to_pymysql(
    safe_sql: str,
    params: Sequence[Any] | None,
) -> tuple[str, tuple[Any, ...] | None]:
    """Validate placeholder count and convert unquoted '?' to PyMySQL '%s'."""
    qmark_positions: list[int] = []
    i = 0
    n = len(safe_sql)
    quote: str | None = None
    while i < n:
        ch = safe_sql[i]
        if quote is not None:
            if quote in ("'", '"') and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and safe_sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "?":
            qmark_positions.append(i)
        i += 1

    if params is None:
        if qmark_positions:
            raise ValueError("SQL 包含参数占位符但未提供 params")
        return safe_sql, None

    if isinstance(params, (str, bytes)):
        raise TypeError("params 必须为序列，不能直接传字符串")
    param_tuple = tuple(params)
    if len(qmark_positions) != len(param_tuple):
        raise ValueError(
            f"SQL 参数数量不匹配: 需要 {len(qmark_positions)} 个，实际提供 {len(param_tuple)} 个"
        )
    if not qmark_positions:
        return safe_sql, None

    qmark_set = set(qmark_positions)
    out: list[str] = []
    for idx, ch in enumerate(safe_sql):
        if idx in qmark_set:
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out), param_tuple


def validate_readonly_view_sql(
    view_sql: str,
    *,
    forbid_external_catalog: bool,
    dialect: str = "doris",
    allow_placeholders: bool = False,
) -> str:
    """Validate that a logical view SQL is a single read-only query without executable comments."""
    cleaned = view_sql.strip().rstrip(";").strip()
    if not cleaned:
        raise ValueError("view_sql 不能为空")
    if has_executable_comment_or_hint(cleaned):
        raise ValueError("view_sql 禁止可执行注释或优化器 Hint")
    try:
        statements = [stmt for stmt in sqlglot.parse(cleaned, read=dialect) if stmt is not None]
    except SqlglotError as exc:
        raise ValueError(f"view_sql 语法错误: {exc}") from exc

    if len(statements) != 1 or not isinstance(statements[0], _ALLOWED_VIEW_ROOTS):
        raise ValueError("view_sql 必须为单条只读 SELECT 查询")
    root = statements[0]
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_VIEW_NODES):
            raise ValueError(f"view_sql 包含禁止语法: {type(node).__name__}")
        if not allow_placeholders and isinstance(node, exp.Placeholder):
            raise ValueError("view_sql 禁止包含参数占位符")
        if isinstance(node, exp.Table):
            if isinstance(node.this, (exp.Func, exp.Anonymous)):
                raise ValueError(f"view_sql 禁止表值函数: {node.this.sql_name()}")
            if forbid_external_catalog and node.catalog and node.catalog.casefold() != "internal":
                raise ValueError(f"Doris 禁止访问外部联邦 Catalog: {node.catalog}")
        if isinstance(node, exp.Anonymous) and node.name.casefold() in _DANGEROUS_VIEW_FUNCS:
            raise ValueError(f"view_sql 禁止危险函数: {node.name}")
        if isinstance(node, exp.Func) and node.sql_name().casefold() in _DANGEROUS_VIEW_FUNCS:
            raise ValueError(f"view_sql 禁止危险函数: {node.sql_name()}")
    return root.sql(dialect=dialect, comments=False)


def _row_value(row: Any, key: str, index: int = 0) -> Any:
    if isinstance(row, Mapping):
        if key in row:
            return row[key]
        key_cf = key.casefold()
        for existing_key, val in row.items():
            if str(existing_key).casefold() == key_cf:
                return val
        raise KeyError(key)
    return row[index]


def _build_table_filter_clause(
    tables: tuple[str, ...],
    prefixes: tuple[str, ...],
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if tables:
        placeholders = ", ".join("%s" for _ in tables)
        clauses.append(f"TABLE_NAME IN ({placeholders})")
        params.extend(tables)
    for pref in prefixes:
        clauses.append("TABLE_NAME LIKE %s ESCAPE '\\\\'")
        params.append(f"{escape_like_prefix(pref)}%")
    if not clauses:
        return "", []
    return f" AND ({' OR '.join(clauses)})", params


def _matches_table_filter(
    table_name: str,
    tables: tuple[str, ...],
    prefixes: tuple[str, ...],
    all_tables: bool,
) -> bool:
    if all_tables and not tables and not prefixes:
        return True
    if tables and table_name in tables:
        return True
    if prefixes and any(table_name.startswith(pref) for pref in prefixes):
        return True
    return False


class WarehouseAdapter(ABC):
    """Pluggable read-only warehouse adapter offloaded to bounded threads."""

    engine_type: WarehouseEngine
    default_query_timeout_sec: int = 30

    def __init__(
        self,
        config: DatasourceConnectionConfig,
        *,
        connect_fn: ConnectionFactory | None = None,
    ) -> None:
        self._config = config
        self._validate_catalog_and_db(config.database_name, None)
        self._connect_fn: ConnectionFactory = connect_fn or pymysql.connect
        self._semaphore = asyncio.Semaphore(config.options.max_concurrency)

    @property
    def effective_query_timeout_sec(self) -> int:
        """Return explicit timeout or engine-specific default (Doris 30s, MySQL 15s)."""
        configured = self._config.options.query_timeout_sec
        return self.default_query_timeout_sec if configured is None else configured

    def _open_connection(self, *, database: str | None = None) -> Any:
        opts = self._config.options
        timeout_sec = self.effective_query_timeout_sec
        target_db = self._config.database_name if database is None else database
        conn = self._connect_fn(
            host=self._config.host,
            port=self._config.port,
            user=self._config.username,
            password=self._config.password,
            database=target_db,
            connect_timeout=opts.connect_timeout_sec,
            read_timeout=timeout_sec,
            write_timeout=timeout_sec,
            charset="utf8mb4",
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
        )
        try:
            self._configure_session(conn, database=database)
        except Exception:
            conn.close()
            raise
        return conn

    async def _run_sync(self, fn: Callable[[], _T]) -> _T:
        async with self._semaphore:
            return await asyncio.to_thread(fn)

    def _fetch_tables_and_columns(
        self,
        cursor: Any,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> tuple[list[tuple[str, str, str]], dict[str, list[dict[str, Any]]]]:
        """Query information_schema.tables and columns shared by Doris and MySQL."""
        filter_sql, filter_params = _build_table_filter_clause(tables, prefixes)
        table_sql = (
            "SELECT TABLE_NAME, TABLE_TYPE, TABLE_COMMENT "
            "FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')"
            f"{filter_sql} ORDER BY TABLE_NAME"
        )
        cursor.execute(table_sql, [database, *filter_params])
        matched_tables: list[tuple[str, str, str]] = []
        for row in cursor.fetchall():
            t_name = str(_row_value(row, "TABLE_NAME", 0))
            if not _matches_table_filter(t_name, tables, prefixes, all_tables):
                continue
            t_type = str(_row_value(row, "TABLE_TYPE", 1)).upper()
            t_comment = str(_row_value(row, "TABLE_COMMENT", 2) or "")
            matched_tables.append((t_name, t_type, t_comment))

        if not matched_tables:
            return [], {}

        table_names = [item[0] for item in matched_tables]
        placeholders = ", ".join("%s" for _ in table_names)
        col_sql = (
            "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, "
            "IS_NULLABLE, COLUMN_KEY, COLUMN_COMMENT "
            "FROM information_schema.columns "
            f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({placeholders}) "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION"
        )
        cursor.execute(col_sql, [database, *table_names])
        cols_by_table: dict[str, list[dict[str, Any]]] = {name: [] for name in table_names}
        for row in cursor.fetchall():
            t_name = str(_row_value(row, "TABLE_NAME", 0))
            if t_name in cols_by_table:
                cols_by_table[t_name].append(
                    {
                        "column_name": str(_row_value(row, "COLUMN_NAME", 1)),
                        "data_type": str(_row_value(row, "DATA_TYPE", 2) or "").casefold(),
                        "raw_type": str(_row_value(row, "COLUMN_TYPE", 3) or "").casefold(),
                        "is_nullable": str(_row_value(row, "IS_NULLABLE", 4) or "").upper()
                        == "YES",
                        "column_key": str(_row_value(row, "COLUMN_KEY", 5) or "").upper(),
                        "db_comment": str(_row_value(row, "COLUMN_COMMENT", 6) or ""),
                    }
                )
        return matched_tables, cols_by_table

    @abstractmethod
    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        """Apply engine-specific read-only and resource guardrails on a new session."""

    @abstractmethod
    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        """Validate catalog/database boundaries and return safe target database name."""

    @abstractmethod
    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        """Synchronously introspect physical table and column metadata."""

    @abstractmethod
    def _check_cost_sync(
        self,
        database: str,
        safe_sql: str,
        config: CostCheckConfig,
        *,
        single_row_cross_join_safe: bool,
        safe_cross_join_count: int | None = None,
    ) -> CostCheckResult:
        """Synchronously execute EXPLAIN and evaluate engine-specific physical cost."""

    async def check_cost(
        self,
        sql: str,
        *,
        config: CostCheckConfig | None = None,
        single_row_cross_join_safe: bool = False,
        safe_cross_join_count: int | None = None,
        database: str | None = None,
        catalog: str | None = None,
    ) -> CostCheckResult:
        """Run engine-specific EXPLAIN physical cost pre-check without scanning data."""
        target_db = self._validate_catalog_and_db(database, catalog)
        if has_executable_comment_or_hint(sql):
            raise ValueError("EXPLAIN 成本预检禁止可执行注释或优化器 Hint")
        safe_sql = validate_readonly_view_sql(
            sql,
            forbid_external_catalog=(self.engine_type == "doris"),
            dialect=self.engine_type,
        )
        effective_cfg = config or CostCheckConfig()
        return await self._run_sync(
            lambda: self._check_cost_sync(
                target_db,
                safe_sql,
                effective_cfg,
                single_row_cross_join_safe=single_row_cross_join_safe,
                safe_cross_join_count=safe_cross_join_count,
            )
        )

    async def inspect_tables(
        self,
        *,
        database: str | None = None,
        tables: Sequence[str] | None = None,
        prefixes: Sequence[str] | None = None,
        all_tables: bool = False,
        catalog: str | None = None,
    ) -> list[PhysicalTableSchema]:
        """Inspect matching warehouse tables under explicit scope and catalog guardrails."""
        target_db = self._validate_catalog_and_db(database, catalog)
        clean_tables, clean_prefixes = validate_table_filter(
            tables=tables, prefixes=prefixes, all_tables=all_tables
        )
        return await self._run_sync(
            lambda: self._inspect_tables_sync(target_db, clean_tables, clean_prefixes, all_tables)
        )

    async def probe_max_value(
        self,
        *,
        partition_column: str,
        database: str | None = None,
        table_name: str | None = None,
        view_sql: str | None = None,
        catalog: str | None = None,
    ) -> Any:
        """Execute lightweight SELECT MAX(partition_column) for a table or logical view."""
        q_col = quote_backtick(partition_column, "partition_column")
        target_db = self._validate_catalog_and_db(database, catalog)
        if view_sql is not None:
            cleaned_view = validate_readonly_view_sql(
                view_sql,
                forbid_external_catalog=(self.engine_type == "doris"),
                dialect=self.engine_type,
            )
            sql = f"SELECT MAX({q_col}) AS max_val FROM (\n{cleaned_view}\n) AS _dp_wm"
        else:
            if not table_name:
                raise ValueError("探测物理表水位线必须指定 table_name")
            q_db = quote_backtick(target_db, "database_name")
            q_tbl = quote_backtick(table_name, "table_name")
            sql = f"SELECT MAX({q_col}) AS max_val FROM {q_db}.{q_tbl}"

        def _query() -> Any:
            conn = self._open_connection(database=target_db)
            try:
                with conn.cursor() as cursor:
                    cursor.execute(sql)
                    row = cursor.fetchone()
                    if row is None:
                        return None
                    return _row_value(row, "max_val", 0)
            finally:
                conn.close()

        return await self._run_sync(_query)

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a validated read-only SELECT query with hard row truncation."""
        if not 1 <= max_rows <= MAX_FETCH_ROWS_HARD_CAP:
            raise ValueError(f"max_rows 必须在 1 到 {MAX_FETCH_ROWS_HARD_CAP} 之间")
        if isinstance(params, (str, bytes)):
            raise TypeError("params 必须为序列，不能直接传字符串")
        target_db = self._validate_catalog_and_db(database, catalog)
        if has_executable_comment_or_hint(sql):
            raise ValueError("只读查询禁止可执行注释或优化器 Hint")
        normalized_sql = _normalize_percent_s_to_qmark(sql) if params is not None else sql
        safe_sql = validate_readonly_view_sql(
            normalized_sql,
            forbid_external_catalog=(self.engine_type == "doris"),
            dialect=self.engine_type,
            allow_placeholders=True,
        )
        bound_sql, bound_params = _bind_qmark_to_pymysql(safe_sql, params)

        def _query() -> list[dict[str, Any]]:
            conn = self._open_connection(database=target_db)
            try:
                with conn.cursor() as cursor:
                    if bound_params is None:
                        cursor.execute(bound_sql)
                    else:
                        cursor.execute(bound_sql, bound_params)
                    raw_rows = cursor.fetchmany(max_rows)
                    if not raw_rows:
                        return []
                    desc_cols = [col[0] for col in (getattr(cursor, "description", None) or ())]
                    rows: list[dict[str, Any]] = []
                    for item in raw_rows:
                        if isinstance(item, Mapping):
                            rows.append(dict(item))
                        else:
                            rows.append(dict(zip(desc_cols, item, strict=False)))
                    return rows
            finally:
                conn.close()

        return await self._run_sync(_query)

    async def fetch_table_column_signatures(
        self,
        *,
        table_names: Sequence[str],
        database: str | None = None,
        catalog: str | None = None,
    ) -> dict[str, tuple[tuple[str, str, str], ...]]:
        """Batch-fetch ordered (column_name, data_type, raw_type) via INFORMATION_SCHEMA."""
        target_db = self._validate_catalog_and_db(database, catalog)
        clean_names: list[str] = []
        seen: set[str] = set()
        for raw in table_names:
            name = validate_sql_identifier(raw, "table_name")
            if name not in seen:
                seen.add(name)
                clean_names.append(name)
        if not clean_names:
            return {}

        placeholders = ", ".join("%s" for _ in clean_names)
        col_sql = (
            "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE "
            "FROM information_schema.columns "
            f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({placeholders}) "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION"
        )

        def _query() -> dict[str, tuple[tuple[str, str, str], ...]]:
            conn = self._open_connection(database=target_db)
            try:
                with conn.cursor() as cursor:
                    cursor.execute(col_sql, [target_db, *clean_names])
                    grouped: dict[str, list[tuple[str, str, str]]] = {}
                    for row in cursor.fetchall():
                        t_name = str(_row_value(row, "TABLE_NAME", 0))
                        col_name = str(_row_value(row, "COLUMN_NAME", 1))
                        data_type = str(_row_value(row, "DATA_TYPE", 2) or "").casefold()
                        raw_type = str(_row_value(row, "COLUMN_TYPE", 3) or "").casefold()
                        grouped.setdefault(t_name, []).append(
                            (col_name, data_type, raw_type or data_type)
                        )
                    return {t_name: tuple(cols) for t_name, cols in grouped.items()}
            finally:
                conn.close()

        return await self._run_sync(_query)
