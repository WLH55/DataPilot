"""Generic Doris/MySQL DDL parsers, PII/date detectors, and circuit-broken semantic drafter."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.errors import DataPilotError, RecoverableToolError
from datapilot.data.adapters.base import WarehouseAdapter
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    TableCatalogEntry,
    ValueAnchor,
    compute_schema_fingerprint,
)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TABLE_FQN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+(?:TEMPORARY\s+|EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:`[^`]+`\s*\.\s*|\"[^\"]+\"\s*\.\s*|[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?"
    r"(?:`(?P<bt>[^`]+)`|\"(?P<dq>[^\"]+)\"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))\s*\(",
    re.IGNORECASE,
)
_CONSTRAINT_START_RE = re.compile(
    r"^(?:PRIMARY\s+KEY|UNIQUE\s+(?:KEY|INDEX)?|FULLTEXT\s+(?:KEY|INDEX)?|"
    r"SPATIAL\s+(?:KEY|INDEX)?|KEY|INDEX|CONSTRAINT|FOREIGN\s+KEY|CHECK)\b",
    re.IGNORECASE,
)
_MYSQL_PK_RE = re.compile(r"PRIMARY\s+KEY\s*\(([^)]+)\)", re.IGNORECASE)
_DORIS_KEY_RE = re.compile(
    r"\b(UNIQUE|AGGREGATE|DUPLICATE|PRIMARY)\s+KEY\s*\(([^)]+)\)", re.IGNORECASE
)
_MYSQL_ENGINE_RE = re.compile(r"\bENGINE\s*=\s*([A-Za-z0-9_]+)", re.IGNORECASE)
_PARTITION_BY_RE = re.compile(
    r"\b(?:AUTO\s+)?PARTITION\s+BY\s+(?:RANGE|LIST|HASH|KEY)(?:\s+COLUMNS)?\s*\(",
    re.IGNORECASE,
)
_COMMENT_RE = re.compile(
    r"\bCOMMENT\s*=?\s*(?:'((?:\\.|''|[^'\\])*)'|\"((?:\\.|\"\"|[^\"\\])*)\")",
    re.IGNORECASE,
)
_VERSION_COMMENT_RE = re.compile(r"/\*!\d+\s*(.*?)\*/", re.DOTALL)
_COL_LINE_RE = re.compile(
    r"^(?:`(?P<bt>[^`]+)`|\"(?P<dq>[^\"]+)\"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))\s+(?P<rest>.+)$",
    re.DOTALL,
)
_IDENT_EXTRACT_RE = re.compile(r"`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*)")
_PARTITION_FUNC_NAMES = frozenset(
    {"date_trunc", "time_slice", "to_days", "year", "month", "day", "unix_timestamp", "date_format"}
)

_TEMPORAL_BASE_TYPES = frozenset({"date", "datetime", "datetimev2", "datev2", "timestamp", "time"})
_INT_BASE_TYPES = frozenset(
    {"tinyint", "smallint", "mediumint", "int", "integer", "bigint", "largeint"}
)
_NUMERIC_BASE_TYPES = _INT_BASE_TYPES | frozenset(
    {"decimal", "decimalv3", "numeric", "float", "double", "real"}
)
_NON_SCALAR_BASE_TYPES = frozenset(
    {
        "json",
        "jsonb",
        "array",
        "map",
        "struct",
        "variant",
        "bitmap",
        "hll",
        "quantile_state",
        "blob",
        "tinyblob",
        "mediumblob",
        "longblob",
        "binary",
        "varbinary",
        "text",
        "mediumtext",
        "longtext",
        "geometry",
    }
)

_PII_SAFE_PREFIXES = frozenset(
    {"no", "has", "is", "can", "enable", "allow", "require", "need", "verify", "verified", "check"}
)
_PII_SAFE_CONTACT_SUFFIXES = frozenset(
    {
        "hash",
        "hashed",
        "md5",
        "sha1",
        "sha256",
        "sha512",
        "digest",
        "masked",
        "mask",
        "count",
        "cnt",
        "flag",
        "status",
        "type",
        "domain",
        "provider",
        "verified",
        "valid",
        "length",
        "len",
        "exists",
        "enabled",
    }
)
_PII_SAFE_CREDENTIAL_SUFFIXES = frozenset(
    {
        "count",
        "cnt",
        "flag",
        "status",
        "type",
        "verified",
        "valid",
        "length",
        "len",
        "exists",
        "enabled",
    }
)
_PII_EXACT_SAFE_NAMES = frozenset(
    {"username", "user_name", "nickname", "nick_name", "display_name", "user_id", "uid"}
)
_PII_CONTACT_TOKENS = frozenset(
    {
        "phone",
        "mobile",
        "telephone",
        "cellphone",
        "tel",
        "email",
        "mail",
        "ssn",
        "passport",
        "openid",
        "unionid",
        "bankcard",
        "creditcard",
        "realname",
        "idcard",
    }
)
_PII_CREDENTIAL_TOKENS = frozenset({"password", "passwd", "pwd", "secret", "token"})
_PII_CONTACT_PHRASES = frozenset(
    {
        ("id", "card"),
        ("identity", "card"),
        ("real", "name"),
        ("full", "name"),
        ("true", "name"),
        ("bank", "card"),
        ("credit", "card"),
        ("card", "number"),
        ("card", "no"),
    }
)
_PII_CREDENTIAL_PHRASES = frozenset(
    {("access", "key"), ("private", "key"), ("secret", "key"), ("api", "key")}
)

_DATE_FORMAT_SPECS: tuple[tuple[str, int, bool], ...] = (
    ("%Y-%m-%d %H:%M:%S", 19, False),
    ("%Y-%m-%d", 10, False),
    ("%Y/%m/%d", 10, False),
    ("%Y%m%d", 8, True),
)


@runtime_checkable
class _SupportsShowCreateTable(Protocol):
    async def show_create_table(self, table_fqn: str) -> str: ...


class ParsedColumnDdl(BaseModel):
    """Intermediate parsed column definition extracted from CREATE TABLE DDL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    column_name: str
    data_type: str
    is_nullable: bool = True
    comment: str = ""
    ordinal_position: int = Field(default=0, ge=0)


class ParsedTableDdl(BaseModel):
    """Intermediate parsed table schema extracted from Doris or MySQL DDL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_name: str
    columns: tuple[ParsedColumnDdl, ...]
    primary_key: tuple[str, ...] = ()
    storage_model: str | None = None
    partition_column: str | None = None
    partition_format: Literal["date", "int_yyyymmdd"] = "date"
    table_comment: str = ""


class DraftResult(BaseModel):
    """Structured output of SemanticDrafter across one datasource."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tables: tuple[TableCatalogEntry, ...] = ()
    anchors: tuple[ValueAnchor, ...] = ()
    sampling_circuit_opened: bool = False
    errors: tuple[str, ...] = ()


def is_likely_pii_column(column_name: str) -> bool:
    """Conservative Tier-1 PII matcher using anchored normalized tokens to avoid false positives."""
    cleaned = column_name.strip().lower()
    if not cleaned or cleaned in _PII_EXACT_SAFE_NAMES:
        return False
    split_camel = _CAMEL_BOUNDARY_RE.sub(r"\1\3_\2\4", column_name.strip()).lower()
    tokens = [tok for tok in _TOKEN_SPLIT_RE.split(split_camel) if tok]
    if not tokens or tokens[0] in _PII_SAFE_PREFIXES:
        return False

    pairs = set(zip(tokens, tokens[1:], strict=False))
    has_credential = bool(
        (set(tokens) & _PII_CREDENTIAL_TOKENS) or (pairs & _PII_CREDENTIAL_PHRASES)
    )
    if has_credential:
        return tokens[-1] not in _PII_SAFE_CREDENTIAL_SUFFIXES

    has_contact = bool((set(tokens) & _PII_CONTACT_TOKENS) or (pairs & _PII_CONTACT_PHRASES))
    if has_contact:
        return tokens[-1] not in _PII_SAFE_CONTACT_SUFFIXES
    return False


def infer_date_format(values: Sequence[Any]) -> str | None:
    """Verify 100% of non-null samples match one supported strptime format strictly."""
    cleaned = [str(v).strip() for v in values if v is not None and str(v).strip()]
    if not cleaned:
        return None
    for fmt, expected_len, require_digits in _DATE_FORMAT_SPECS:
        matched_all = True
        for sample in cleaned:
            if len(sample) != expected_len or (require_digits and not sample.isdigit()):
                matched_all = False
                break
            try:
                parsed = datetime.strptime(sample, fmt)
            except ValueError:
                matched_all = False
                break
            if parsed.strftime(fmt) != sample:
                matched_all = False
                break
            if require_digits and not (1970 <= parsed.year <= 2100):
                matched_all = False
                break
        if matched_all:
            return fmt
    return None


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    quote: str | None = None
    idx = open_idx
    length = len(text)
    while idx < length:
        ch = text[idx]
        if quote is not None:
            if ch == "\\" and quote != "`" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                if idx + 1 < length and text[idx + 1] == quote:
                    idx += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return idx
        idx += 1
    raise ValueError("Unclosed parenthesis in CREATE TABLE DDL.")


def _split_top_level_csv(block: str) -> list[str]:
    items: list[str] = []
    start = 0
    paren_depth = 0
    angle_depth = 0
    quote: str | None = None
    idx = 0
    length = len(block)
    while idx < length:
        ch = block[idx]
        if quote is not None:
            if ch == "\\" and quote != "`" and idx + 1 < length:
                idx += 2
                continue
            if ch == quote:
                if idx + 1 < length and block[idx + 1] == quote:
                    idx += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif ch == "<":
                angle_depth += 1
            elif ch == ">":
                angle_depth = max(0, angle_depth - 1)
            elif ch == "," and paren_depth == 0 and angle_depth == 0:
                piece = block[start:idx].strip()
                if piece:
                    items.append(piece)
                start = idx + 1
        idx += 1
    tail = block[start:].strip()
    if tail:
        items.append(tail)
    return items


def _extract_identifiers(expr: str) -> tuple[str, ...]:
    found: list[str] = []
    for match in _IDENT_EXTRACT_RE.finditer(expr):
        raw = match.group(1) or match.group(2) or match.group(3)
        if raw:
            ident = raw.strip().lower()
            if ident not in found:
                found.append(ident)
    return tuple(found)


def _extract_data_type(rest: str) -> str:
    idx = 0
    length = len(rest)
    while idx < length and rest[idx].isspace():
        idx += 1
    start = idx
    while idx < length and (rest[idx].isalnum() or rest[idx] == "_"):
        idx += 1
    while idx < length and rest[idx].isspace():
        idx += 1
    if idx < length and rest[idx] in ("(", "<"):
        open_ch = rest[idx]
        close_ch = ")" if open_ch == "(" else ">"
        depth = 0
        quote: str | None = None
        while idx < length:
            ch = rest[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < length:
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
            else:
                if ch in ("'", '"', "`"):
                    quote = ch
                elif ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        idx += 1
                        break
            idx += 1
    dtype = rest[start:idx].strip()
    after = rest[idx:].lstrip()
    for modifier in ("unsigned", "zerofill", "precision", "varying"):
        if re.match(rf"^{modifier}\b", after, re.IGNORECASE):
            dtype = f"{dtype} {modifier}"
            after = after[len(modifier) :].lstrip()
    return dtype.lower()


def _extract_comment(text: str) -> str:
    match = _COMMENT_RE.search(text)
    if not match:
        return ""
    raw = match.group(1) if match.group(1) is not None else (match.group(2) or "")
    return raw.replace("''", "'").replace('\\"', '"').replace("\\'", "'").strip()


def _extract_partition_column(tail: str, column_names: set[str]) -> str | None:
    unwrapped = _VERSION_COMMENT_RE.sub(lambda m: f" {m.group(1)} ", tail)
    match = _PARTITION_BY_RE.search(unwrapped)
    if not match:
        return None
    open_paren = match.end() - 1
    try:
        close_paren = _find_matching_paren(unwrapped, open_paren)
    except ValueError:
        return None
    inside = unwrapped[open_paren + 1 : close_paren]
    candidates = [
        ident for ident in _extract_identifiers(inside) if ident not in _PARTITION_FUNC_NAMES
    ]
    for ident in candidates:
        if ident in column_names:
            return ident
    return candidates[0] if candidates else None


def _base_sql_type(data_type: str) -> str:
    token = re.split(r"[\s(<]", data_type.strip().lower(), maxsplit=1)[0]
    return token


def _infer_partition_format(
    partition_column: str | None, columns: Sequence[ParsedColumnDdl]
) -> Literal["date", "int_yyyymmdd"]:
    if partition_column is None:
        return "date"
    for col in columns:
        if col.column_name == partition_column:
            return "int_yyyymmdd" if _base_sql_type(col.data_type) in _INT_BASE_TYPES else "date"
    return "date"


def _parse_create_table_common(ddl: str, *, dialect: Literal["doris", "mysql"]) -> ParsedTableDdl:
    header_match = _CREATE_TABLE_RE.search(ddl)
    if not header_match:
        raise ValueError(f"Unsupported or invalid {dialect} CREATE TABLE DDL.")
    raw_table = (
        header_match.group("bt") or header_match.group("dq") or header_match.group("bare") or ""
    )
    table_name = raw_table.strip().lower()
    open_idx = header_match.end() - 1
    close_idx = _find_matching_paren(ddl, open_idx)
    body = ddl[open_idx + 1 : close_idx]
    tail = ddl[close_idx + 1 :]

    columns: list[ParsedColumnDdl] = []
    mysql_pk: list[str] = []
    ordinal = 0
    for item in _split_top_level_csv(body):
        if _CONSTRAINT_START_RE.match(item):
            pk_match = _MYSQL_PK_RE.search(item)
            if pk_match and not mysql_pk:
                mysql_pk.extend(_extract_identifiers(pk_match.group(1)))
            continue
        col_match = _COL_LINE_RE.match(item)
        if not col_match:
            continue
        raw_col = col_match.group("bt") or col_match.group("dq") or col_match.group("bare") or ""
        col_name = raw_col.strip().lower()
        rest = col_match.group("rest")
        data_type = _extract_data_type(rest)
        if not data_type:
            continue
        ordinal += 1
        is_nullable = not bool(re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE))
        if re.search(r"\bPRIMARY\s+KEY\b", rest, re.IGNORECASE) and col_name not in mysql_pk:
            mysql_pk.append(col_name)
        columns.append(
            ParsedColumnDdl(
                column_name=col_name,
                data_type=data_type,
                is_nullable=is_nullable,
                comment=_extract_comment(rest),
                ordinal_position=ordinal,
            )
        )

    col_name_set = {col.column_name for col in columns}
    storage_model: str | None = None
    primary_key: tuple[str, ...] = tuple(mysql_pk)
    if dialect == "doris":
        doris_key = _DORIS_KEY_RE.search(tail)
        if doris_key:
            storage_model = doris_key.group(1).upper()
            primary_key = _extract_identifiers(doris_key.group(2))
    else:
        eng_match = _MYSQL_ENGINE_RE.search(tail)
        if eng_match:
            storage_model = eng_match.group(1).upper()

    partition_column = _extract_partition_column(tail, col_name_set)
    partition_format = _infer_partition_format(partition_column, columns)
    comment_section = re.split(
        r"\b(?:PARTITION\s+BY|DISTRIBUTED\s+BY|PROPERTIES)\b", tail, maxsplit=1, flags=re.IGNORECASE
    )[0]
    table_comment = _extract_comment(comment_section)

    return ParsedTableDdl(
        table_name=table_name,
        columns=tuple(columns),
        primary_key=primary_key,
        storage_model=storage_model,
        partition_column=partition_column,
        partition_format=partition_format,
        table_comment=table_comment,
    )


def parse_doris_create_table(ddl: str) -> ParsedTableDdl:
    """Parse Apache Doris SHOW CREATE TABLE DDL into columns, key model, and partition metadata."""
    return _parse_create_table_common(ddl, dialect="doris")


def parse_mysql_create_table(ddl: str) -> ParsedTableDdl:
    """Parse MySQL SHOW CREATE TABLE DDL into columns, primary key, engine, and partition."""
    return _parse_create_table_common(ddl, dialect="mysql")


def _infer_logical_type(
    column_name: str, data_type: str, *, is_pk: bool, is_partition: bool
) -> tuple[LogicalDataType, bool]:
    base = _base_sql_type(data_type)
    if base in _TEMPORAL_BASE_TYPES:
        return LogicalDataType.TEMPORAL, True
    if base in ("bool", "boolean") or data_type.lower().startswith("tinyint(1)"):
        return LogicalDataType.BOOLEAN, False
    if base in _NUMERIC_BASE_TYPES:
        if is_pk or is_partition or column_name == "id" or column_name.endswith("_id"):
            return LogicalDataType.DIMENSION, False
        return LogicalDataType.NUMERIC, False
    return LogicalDataType.DIMENSION, False


def _quote_table_fqn(table_fqn: str) -> str:
    cleaned = table_fqn.strip().lower()
    if not _TABLE_FQN_RE.match(cleaned):
        raise ValueError(f"Unsafe table identifier for drafting: {table_fqn!r}")
    return ".".join(f"`{part}`" for part in cleaned.split("."))


def _quote_ident(ident: str) -> str:
    cleaned = ident.strip().lower()
    if not _IDENT_RE.match(cleaned):
        raise ValueError(f"Unsafe column identifier for drafting: {ident!r}")
    return f"`{cleaned}`"


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, RecoverableToolError) and exc.code == "WAREHOUSE_QUERY_TIMEOUT"


def _sql_string_literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


class SemanticDrafter:
    """Generic read-only schema inspector and circuit-broken sampler for Doris and MySQL."""

    def __init__(
        self,
        adapter: WarehouseAdapter,
        *,
        datasource_id: str,
        dialect: str | None = None,
        sample_limit: int = 1_000,
        max_consecutive_timeouts: int = 3,
        max_anchors_per_column: int = 50,
        max_anchor_distinct_ratio: float = 0.25,
        max_anchor_cardinality: int = 100,
    ) -> None:
        if sample_limit < 1:
            raise ValueError("sample_limit must be >= 1.")
        if max_consecutive_timeouts < 1:
            raise ValueError("max_consecutive_timeouts must be >= 1.")
        self._adapter = adapter
        self._datasource_id = datasource_id.strip()
        if not self._datasource_id:
            raise ValueError("datasource_id must be non-empty.")
        self._dialect = (dialect or adapter.dialect).strip().lower()
        if self._dialect not in ("doris", "mysql"):
            raise ValueError(f"Unsupported drafter dialect: {self._dialect!r}")
        self._sample_limit = sample_limit
        self._max_consecutive_timeouts = max_consecutive_timeouts
        self._max_anchors_per_column = max_anchors_per_column
        self._max_anchor_distinct_ratio = max_anchor_distinct_ratio
        self._max_anchor_cardinality = max_anchor_cardinality

    async def _discover_tables(self) -> list[tuple[str, int | None, str]]:
        sql = (
            "SELECT TABLE_NAME AS table_name, TABLE_ROWS AS table_rows, "
            "TABLE_COMMENT AS table_comment "
            "FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_TYPE IN ('BASE TABLE', 'VIEW') "
            "ORDER BY TABLE_NAME"
        )
        res = await self._adapter.execute_query(sql, max_rows=5_000)
        discovered: list[tuple[str, int | None, str]] = []
        for row in res.rows:
            lowered = {str(k).lower(): v for k, v in row.items()}
            raw_name = lowered.get("table_name")
            if raw_name is None:
                continue
            name = str(raw_name).strip().lower()
            if not _TABLE_FQN_RE.match(name):
                continue
            raw_rows = lowered.get("table_rows")
            row_est = (
                int(raw_rows) if isinstance(raw_rows, (int, float)) and raw_rows >= 0 else None
            )
            comment = str(lowered.get("table_comment") or "").strip()
            discovered.append((name, row_est, comment))
        return discovered

    async def _inspect_table_via_information_schema(self, table_fqn: str) -> ParsedTableDdl:
        table_only = table_fqn.rsplit(".", 1)[-1]
        col_sql = (
            "SELECT COLUMN_NAME AS column_name, COLUMN_TYPE AS column_type, "
            "DATA_TYPE AS data_type, IS_NULLABLE AS is_nullable, COLUMN_KEY AS column_key, "
            "COLUMN_COMMENT AS column_comment, ORDINAL_POSITION AS ordinal_position "
            "FROM information_schema.columns "
            f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = {_sql_string_literal(table_only)} "
            "ORDER BY ORDINAL_POSITION"
        )
        col_res = await self._adapter.execute_query(col_sql, max_rows=2_000)
        columns: list[ParsedColumnDdl] = []
        pks: list[str] = []
        storage_model: str | None = None
        for idx, row in enumerate(col_res.rows, start=1):
            lowered = {str(k).lower(): v for k, v in row.items()}
            col_name = str(lowered.get("column_name") or "").strip().lower()
            if not col_name or not _IDENT_RE.match(col_name):
                continue
            col_type = (
                str(lowered.get("column_type") or lowered.get("data_type") or "varchar")
                .strip()
                .lower()
            )
            is_nullable = str(lowered.get("is_nullable") or "YES").upper() != "NO"
            col_key = str(lowered.get("column_key") or "").upper()
            if col_key in ("PRI", "UNI", "AGG", "DUP"):
                pks.append(col_name)
                if self._dialect == "doris" and storage_model is None:
                    storage_model = {
                        "UNI": "UNIQUE",
                        "AGG": "AGGREGATE",
                        "DUP": "DUPLICATE",
                        "PRI": "PRIMARY",
                    }[col_key]
            pos = int(lowered.get("ordinal_position") or idx)
            columns.append(
                ParsedColumnDdl(
                    column_name=col_name,
                    data_type=col_type,
                    is_nullable=is_nullable,
                    comment=str(lowered.get("column_comment") or "").strip(),
                    ordinal_position=pos,
                )
            )

        partition_column: str | None = None
        if self._dialect == "mysql":
            part_sql = (
                "SELECT PARTITION_EXPRESSION AS partition_expression "
                "FROM information_schema.partitions "
                "WHERE TABLE_SCHEMA = DATABASE() "
                f"AND TABLE_NAME = {_sql_string_literal(table_only)} "
                "AND PARTITION_EXPRESSION IS NOT NULL LIMIT 1"
            )
            try:
                part_res = await self._adapter.execute_query(part_sql, max_rows=1)
                if part_res.rows:
                    expr = str(next(iter(part_res.rows[0].values())) or "")
                    col_names = {col.column_name for col in columns}
                    for ident in _extract_identifiers(expr):
                        if ident in col_names and ident not in _PARTITION_FUNC_NAMES:
                            partition_column = ident
                            break
            except DataPilotError:
                partition_column = None

        return ParsedTableDdl(
            table_name=table_fqn,
            columns=tuple(columns),
            primary_key=tuple(dict.fromkeys(pks)),
            storage_model=storage_model,
            partition_column=partition_column,
            partition_format=_infer_partition_format(partition_column, columns),
        )

    async def _inspect_table(self, table_fqn: str) -> ParsedTableDdl:
        if isinstance(self._adapter, _SupportsShowCreateTable):
            ddl = await self._adapter.show_create_table(table_fqn)
            if self._dialect == "doris":
                return parse_doris_create_table(ddl)
            return parse_mysql_create_table(ddl)
        return await self._inspect_table_via_information_schema(table_fqn)

    def _build_initial_columns(self, parsed: ParsedTableDdl) -> list[ColumnCatalogEntry]:
        pk_set = set(parsed.primary_key)
        entries: list[ColumnCatalogEntry] = []
        for col in parsed.columns:
            if not _IDENT_RE.match(col.column_name):
                continue
            is_pk = col.column_name in pk_set
            is_part = col.column_name == parsed.partition_column
            is_pii = is_likely_pii_column(col.column_name)
            logical_type, is_time = _infer_logical_type(
                col.column_name, col.data_type, is_pk=is_pk, is_partition=is_part
            )
            entries.append(
                ColumnCatalogEntry(
                    column_name=col.column_name,
                    data_type=col.data_type,
                    logical_type=logical_type,
                    description=col.comment,
                    additivity=Additivity.NONE,
                    is_nullable=col.is_nullable,
                    is_primary_key=is_pk,
                    is_partition_key=is_part,
                    is_time_column=is_time,
                    is_pii=is_pii,
                    is_forbidden=is_pii,
                    ordinal_position=col.ordinal_position,
                    status="draft",
                )
            )
        return entries

    def _eligible_sample_columns(
        self, columns: Sequence[ColumnCatalogEntry], pk_len: int
    ) -> list[ColumnCatalogEntry]:
        eligible: list[ColumnCatalogEntry] = []
        for col in columns:
            if col.is_pii or col.is_forbidden:
                continue
            if col.is_primary_key and pk_len == 1:
                continue
            if _base_sql_type(col.data_type) in _NON_SCALAR_BASE_TYPES:
                continue
            eligible.append(col)
        return eligible

    def _profile_column(
        self,
        table_fqn: str,
        col: ColumnCatalogEntry,
        raw_values: Sequence[Any],
        *,
        pk_len: int,
    ) -> tuple[ColumnCatalogEntry, list[ValueAnchor]]:
        non_null = [v for v in raw_values if v is not None]
        if not non_null:
            return col, []

        str_values = [str(v).strip() for v in non_null if str(v).strip()]
        if not str_values:
            return col, []

        counts = Counter(str_values)
        distinct_count = len(counts)
        distinct_ratio = min(1.0, max(0.0, round(distinct_count / len(str_values), 6)))
        date_fmt = infer_date_format(non_null)
        sample_values = tuple(val[:128] for val, _ in counts.most_common(5))

        logical_type = col.logical_type
        is_time = col.is_time_column
        if date_fmt is not None:
            logical_type = LogicalDataType.TEMPORAL
            is_time = True

        updated_col = col.model_copy(
            update={
                "logical_type": logical_type,
                "is_time_column": is_time,
                "distinct_ratio": distinct_ratio,
                "date_format": date_fmt,
                "sample_values": sample_values,
            }
        )

        anchors: list[ValueAnchor] = []
        base_type = _base_sql_type(col.data_type)
        is_dimension_candidate = (
            not updated_col.is_pii
            and not updated_col.is_forbidden
            and not (updated_col.is_primary_key and pk_len == 1)
            and not updated_col.is_time_column
            and updated_col.logical_type is LogicalDataType.DIMENSION
            and base_type not in _NUMERIC_BASE_TYPES
        )
        if (
            is_dimension_candidate
            and distinct_ratio <= self._max_anchor_distinct_ratio
            and distinct_count <= self._max_anchor_cardinality
        ):
            for raw_val, freq in counts.most_common(self._max_anchors_per_column):
                if len(raw_val) > 128:
                    continue
                anchors.append(
                    ValueAnchor(
                        table_fqn=table_fqn,
                        column_name=updated_col.column_name,
                        raw_value=raw_val,
                        normalized_value=raw_val.lower(),
                        frequency=freq,
                    )
                )
        return updated_col, anchors

    async def draft_tables(self, table_names: Sequence[str] | None = None) -> DraftResult:
        """Inspect schemas and run circuit-broken bounded sampling to emit draft catalog entries."""
        errors: list[str] = []
        row_estimates: dict[str, int | None] = {}
        table_comments: dict[str, str] = {}

        if table_names is None:
            discovered = await self._discover_tables()
            target_tables = [name for name, _, _ in discovered]
            row_estimates = {name: rows for name, rows, _ in discovered}
            table_comments = {name: comment for name, _, comment in discovered}
        else:
            target_tables = [name.strip().lower() for name in table_names if name.strip()]

        drafted_tables: list[TableCatalogEntry] = []
        all_anchors: list[ValueAnchor] = []
        consecutive_timeouts = 0
        sampling_circuit_opened = False

        for table_fqn in target_tables:
            try:
                quoted_table = _quote_table_fqn(table_fqn)
                parsed = await self._inspect_table(table_fqn)
            except (DataPilotError, ValueError, TimeoutError) as exc:
                errors.append(f"inspect:{table_fqn}: {exc}")
                continue

            columns = self._build_initial_columns(parsed)
            partition_format = parsed.partition_format

            if not sampling_circuit_opened:
                sample_cols = self._eligible_sample_columns(columns, len(parsed.primary_key))
                if sample_cols:
                    quoted_cols = ", ".join(_quote_ident(c.column_name) for c in sample_cols)
                    sample_sql = (
                        f"SELECT {quoted_cols} FROM {quoted_table} LIMIT {self._sample_limit}"
                    )
                    try:
                        sample_res = await self._adapter.execute_query(
                            sample_sql, max_rows=self._sample_limit
                        )
                        consecutive_timeouts = 0
                        if sample_res.rows:
                            profiled_by_name: dict[str, ColumnCatalogEntry] = {}
                            for col in sample_cols:
                                col_vals = [
                                    row.get(col.column_name)
                                    if col.column_name in row
                                    else next(
                                        (
                                            v
                                            for k, v in row.items()
                                            if str(k).lower() == col.column_name
                                        ),
                                        None,
                                    )
                                    for row in sample_res.rows
                                ]
                                updated, col_anchors = self._profile_column(
                                    table_fqn,
                                    col,
                                    col_vals,
                                    pk_len=len(parsed.primary_key),
                                )
                                profiled_by_name[col.column_name] = updated
                                all_anchors.extend(col_anchors)
                                if (
                                    updated.column_name == parsed.partition_column
                                    and updated.date_format == "%Y%m%d"
                                ):
                                    partition_format = "int_yyyymmdd"
                            columns = [
                                profiled_by_name.get(col.column_name, col) for col in columns
                            ]
                    except (TimeoutError, DataPilotError) as exc:
                        if _is_timeout_error(exc):
                            consecutive_timeouts += 1
                            errors.append(f"sample_timeout:{table_fqn}: {exc}")
                            if consecutive_timeouts >= self._max_consecutive_timeouts:
                                sampling_circuit_opened = True
                        else:
                            errors.append(f"sample_error:{table_fqn}: {exc}")

            fingerprint = compute_schema_fingerprint(
                [(col.column_name, col.data_type) for col in columns]
            )
            time_columns = tuple(col.column_name for col in columns if col.is_time_column)
            description = parsed.table_comment or table_comments.get(table_fqn, "")
            drafted_tables.append(
                TableCatalogEntry(
                    datasource_id=self._datasource_id,
                    dialect=self._dialect,
                    table_fqn=table_fqn,
                    description=description,
                    table_role="fact" if parsed.partition_column else "dimension",
                    storage_model=parsed.storage_model,
                    primary_key=parsed.primary_key,
                    partition_column=parsed.partition_column,
                    partition_format=partition_format,
                    time_columns=time_columns,
                    row_count_estimate=row_estimates.get(table_fqn),
                    schema_fingerprint=fingerprint,
                    status="draft",
                    columns=tuple(columns),
                )
            )

        return DraftResult(
            tables=tuple(drafted_tables),
            anchors=tuple(all_anchors),
            sampling_circuit_opened=sampling_circuit_opened,
            errors=tuple(errors),
        )
