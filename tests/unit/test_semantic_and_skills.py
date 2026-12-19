"""100% offline L1 unit tests for semantic catalog, drafter, store, retriever, and SkillRegistry."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.sql import Delete, Insert, Select, Update

from datapilot.core.contracts import Additivity, ChartType, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult, WarehouseAdapter
from datapilot.data.guardrails import GuardrailContext, validate_and_rewrite_sql
from datapilot.semantic import (
    BusinessEvent,
    BusinessRule,
    CertifiedFewShot,
    ChartTemplateConfig,
    ColumnCatalogEntry,
    MetricRoute,
    SemanticBundle,
    SemanticDrafter,
    SemanticEmbeddingRecord,
    SemanticMetric,
    SemanticRetriever,
    SemanticStore,
    SemanticTerm,
    SkillDefinition,
    SkillKind,
    SkillRegistry,
    SkillScope,
    TableCatalogEntry,
    ValueAnchor,
    compute_schema_fingerprint,
    infer_date_format,
    is_likely_pii_column,
    parse_doris_create_table,
    parse_mysql_create_table,
    rrf_fuse,
)

REPO_SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"


# ---------------------------------------------------------------------------
# Offline PostgreSQL SQLAlchemy Core harness (compiles PG SQL + simulates rows)
# ---------------------------------------------------------------------------


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 1.0
    return 1.0 - (dot / (norm_a * norm_b))


class _FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def one(self) -> dict[str, Any]:
        assert len(self._rows) == 1, f"Expected 1 row, got {len(self._rows)}"
        return dict(self._rows[0])

    def one_or_none(self) -> dict[str, Any] | None:
        return dict(self._rows[0]) if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._rows]


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None, *, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> _FakeMappings:
        return _FakeMappings(self._rows)

    def scalar_one(self) -> Any:
        row = self._rows[0]
        return next(iter(row.values()))

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        return next(iter(self._rows[0].values()))


class _FakePgConnection:
    def __init__(self, engine: _FakePgEngine) -> None:
        self._engine = engine

    async def execute(self, stmt: Any, params: Mapping[str, Any] | None = None) -> _FakeResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        bound = dict(compiled.params)
        if params:
            bound.update(params)
        sql_text = str(compiled)
        self._engine.executed.append((sql_text, bound))
        return self._engine.dispatch(stmt, sql_text, bound)


class _FakePgEngine:
    """In-memory PG engine double compiling all SQLAlchemy Core SQL against postgresql.dialect()."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "semantic_tables": [],
            "semantic_columns": [],
            "semantic_terms": [],
            "semantic_metrics": [],
            "semantic_rules": [],
            "semantic_events": [],
            "value_anchors": [],
            "semantic_fewshots": [],
            "semantic_embeddings": [],
            "skills": [],
        }
        self.executed: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield _FakePgConnection(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield _FakePgConnection(self)

    def _upsert_row(
        self, table_name: str, row: dict[str, Any], conflict_cols: tuple[str, ...]
    ) -> dict[str, Any]:
        store = self.tables[table_name]
        if conflict_cols:
            for existing in store:
                if all(existing.get(col) == row.get(col) for col in conflict_cols):
                    for key, val in row.items():
                        if key not in {"id", "created_at", *conflict_cols}:
                            existing[key] = val
                    return dict(existing)
        new_row = dict(row)
        store.append(new_row)
        return dict(new_row)

    def _filter_rows_for_select(
        self, table_name: str, sql_text: str, bound: dict[str, Any]
    ) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self.tables[table_name]]

        # Handle table joins (semantic_columns/value_anchors joined to semantic_tables)
        if (
            table_name in ("semantic_columns", "value_anchors")
            and "JOIN semantic_tables" in sql_text
        ):
            tbl_by_id = {r["id"]: r for r in self.tables["semantic_tables"]}
            ds_filter = bound.get("datasource_id_1")
            active_statuses = set(bound.get("status_1") or ())
            filtered: list[dict[str, Any]] = []
            for row in rows:
                parent = tbl_by_id.get(row["table_id"])
                if parent is None:
                    continue
                if active_statuses and parent.get("status") not in active_statuses:
                    continue
                if ds_filter is not None and parent.get("datasource_id") != ds_filter:
                    continue
                filtered.append(row)
            rows = filtered

        if table_name == "semantic_embeddings":
            collections = set(bound.get("collection_1") or ())
            dims = bound.get("dimensions_1")
            qvec = bound.get("embedding_1")
            check_active = "EXISTS" in sql_text
            active_statuses = {"certified", "draft"}
            active_tables = {
                r["id"]
                for r in self.tables["semantic_tables"]
                if r.get("status") in active_statuses
            }
            active_cols = {
                r["id"]
                for r in self.tables["semantic_columns"]
                if r.get("status") in active_statuses and r.get("table_id") in active_tables
            }
            active_terms = {
                r["id"] for r in self.tables["semantic_terms"] if r.get("status") in active_statuses
            }
            active_metrics = {
                r["id"]
                for r in self.tables["semantic_metrics"]
                if r.get("status") in active_statuses
            }

            def _is_emb_active(row: dict[str, Any]) -> bool:
                if not check_active:
                    return True
                coll = row["collection"]
                aid = row["asset_id"]
                if coll == "table":
                    return aid in active_tables
                if coll == "column":
                    return aid in active_cols
                if coll == "term":
                    return aid in active_terms
                if coll == "metric":
                    return aid in active_metrics
                return False

            matched = [
                r
                for r in rows
                if (not collections or r["collection"] in collections)
                and (dims is None or r["dimensions"] == dims)
                and _is_emb_active(r)
            ]
            if qvec is not None:
                scored: list[dict[str, Any]] = []
                for r in matched:
                    dist = _cosine_distance(r["embedding"], qvec)
                    scored.append({**r, "distance": dist})
                scored.sort(key=lambda item: item["distance"])
                limit = bound.get("param_1")
                return scored[:limit] if isinstance(limit, int) else scored
            return matched

        if table_name == "skills":
            rows = [r for r in rows if r.get("is_active") is True]
            if "skill_key_1" in bound:
                rows = [r for r in rows if r["skill_key"] == bound["skill_key_1"]]
            if "kind_1" in bound:
                rows = [r for r in rows if r["kind"] == bound["kind_1"]]
            allowed_pairs: set[tuple[str, str]] = {("enterprise", "")}
            for key, val in bound.items():
                if key.startswith("owner_id_"):
                    idx = key.rsplit("_", 1)[-1]
                    scope_val = bound.get(f"scope_{idx}") or bound.get(f"scope_{int(idx) + 1}")
                    if scope_val:
                        allowed_pairs.add((str(scope_val), str(val)))
            # Also match explicit scope_N + owner_id_M pairs in order
            scopes = [v for k, v in sorted(bound.items()) if k.startswith("scope_")]
            owners = [v for k, v in sorted(bound.items()) if k.startswith("owner_id_")]
            non_ent_scopes = [s for s in scopes if s != "enterprise"]
            for s, o in zip(non_ent_scopes, owners, strict=False):
                allowed_pairs.add((str(s), str(o)))
            return [r for r in rows if (r["scope"], r["owner_id"]) in allowed_pairs]

        if table_name == "semantic_tables":
            if "id_1" in bound:
                val = bound["id_1"]
                if isinstance(val, (list, tuple, set)):
                    rows = [r for r in rows if r["id"] in val]
                else:
                    rows = [r for r in rows if r["id"] == val]
            if "datasource_id_1" in bound:
                rows = [r for r in rows if r["datasource_id"] == bound["datasource_id_1"]]
            if "table_fqn_1" in bound:
                val = bound["table_fqn_1"]
                if isinstance(val, (list, tuple, set)):
                    rows = [r for r in rows if r["table_fqn"] in val]
                else:
                    rows = [r for r in rows if r["table_fqn"] == val]
            if "status_1" in bound:
                val = bound["status_1"]
                if isinstance(val, (list, tuple, set)):
                    rows = [r for r in rows if r["status"] in val]
                else:
                    rows = [r for r in rows if r["status"] == val]
            rows.sort(key=lambda r: str(r["table_fqn"]))
            limit = bound.get("param_1")
            if isinstance(limit, int) and "LIMIT" in sql_text:
                rows = rows[:limit]
            return rows

        if table_name == "semantic_columns":
            if "table_id_1" in bound:
                val = bound["table_id_1"]
                if isinstance(val, (list, tuple, set)):
                    rows = [r for r in rows if r["table_id"] in val]
                else:
                    rows = [r for r in rows if r["table_id"] == val]
            rows.sort(key=lambda r: (int(r.get("ordinal_position", 0)), str(r["column_name"])))
            return rows

        if table_name == "semantic_events":
            if "status_1" in bound:
                rows = [r for r in rows if r["status"] == bound["status_1"]]
            if "start_time_1" in bound and "end_time_1" in bound:
                end_dt = bound["start_time_1"]
                start_dt = bound["end_time_1"]
                rows = [
                    r
                    for r in rows
                    if r["start_time"] <= end_dt
                    and (r["end_time"] is None or r["end_time"] >= start_dt)
                ]
            rows.sort(key=lambda r: r["start_time"])
            return rows

        # Generic status + id filter for terms, metrics, rules, fewshots, value_anchors
        if table_name == "value_anchors":
            if "table_id_1" in bound:
                val = bound["table_id_1"]
                if isinstance(val, (list, tuple, set)):
                    rows = [r for r in rows if r["table_id"] in val]
                else:
                    rows = [r for r in rows if r["table_id"] == val]
            return rows

        if "status_1" in bound:
            val = bound["status_1"]
            if isinstance(val, (list, tuple, set)):
                rows = [r for r in rows if r["status"] in val]
            else:
                rows = [r for r in rows if r["status"] == val]
        if "id_1" in bound:
            val = bound["id_1"]
            if isinstance(val, (list, tuple, set)):
                rows = [r for r in rows if r["id"] in val]
            else:
                rows = [r for r in rows if r["id"] == val]
        return rows

    def dispatch(self, stmt: Any, sql_text: str, bound: dict[str, Any]) -> _FakeResult:
        if isinstance(stmt, Insert):
            tbl = stmt.table.name
            row = {col.name: bound[col.name] for col in stmt.table.columns if col.name in bound}
            conflict_cols: tuple[str, ...] = ()
            if getattr(stmt, "_post_values_clause", None) is not None:
                inferred = getattr(stmt._post_values_clause, "inferred_target_elements", None) or ()
                conflict_cols = tuple(
                    el.name if hasattr(el, "name") else str(el) for el in inferred
                )
            saved = self._upsert_row(tbl, row, conflict_cols)
            return _FakeResult([saved], rowcount=1)

        if isinstance(stmt, Update):
            tbl = cast(Any, stmt.table).name
            updated_count = 0
            # Extract new values from bound params without _1 suffix or from stmt._values
            set_vals: dict[str, Any] = {}
            for col_name in (col.name for col in stmt.table.columns):
                if col_name in bound:
                    set_vals[col_name] = bound[col_name]

            for row in self.tables[tbl]:
                match = True
                if "id_1" in bound:
                    target = bound["id_1"]
                    if isinstance(target, (list, tuple, set)):
                        match = match and row["id"] in target
                    else:
                        match = match and row["id"] == target
                if "name_1" in bound:
                    match = match and row.get("name") == bound["name_1"]
                if "table_id_1" in bound:
                    match = match and row.get("table_id") == bound["table_id_1"]
                if "status_1" in bound:
                    match = match and row.get("status") == bound["status_1"]
                if "skill_key_1" in bound:
                    match = match and row.get("skill_key") == bound["skill_key_1"]
                if "scope_1" in bound:
                    match = match and row.get("scope") == bound["scope_1"]
                if "owner_id_1" in bound:
                    match = match and row.get("owner_id") == bound["owner_id_1"]
                if match:
                    row.update(set_vals)
                    updated_count += 1
            return _FakeResult(rowcount=updated_count)

        if isinstance(stmt, Select):
            # Primary FROM table is the first table name referenced after FROM
            froms = stmt.get_final_froms()
            primary = cast(Any, froms[0])
            tbl_name = str(primary.left.name if hasattr(primary, "left") else primary.name)
            rows = self._filter_rows_for_select(tbl_name, sql_text, bound)
            return _FakeResult(rows, rowcount=len(rows))

        if isinstance(stmt, Delete):
            return _FakeResult(rowcount=0)

        raise AssertionError(f"Unhandled SQLAlchemy statement in fake PG engine: {stmt!r}")


# ---------------------------------------------------------------------------
# 1. Doris & MySQL DDL Parsing
# ---------------------------------------------------------------------------


def test_parse_doris_create_table_unique_aggregate_duplicate_and_partitions() -> None:
    doris_unique = """
    CREATE TABLE `daily_campaign_metrics` (
      `stat_date` date NOT NULL COMMENT 'Report date',
      `account_id` bigint NOT NULL,
      `country_code` varchar(16) NULL COMMENT 'ISO country',
      `spend_amount` decimal(18, 4) NOT NULL DEFAULT "0.0000",
      `tag_ids` array<varchar(32)> NULL
    ) ENGINE=OLAP
    UNIQUE KEY(`stat_date`, `account_id`, `country_code`)
    COMMENT 'Daily campaign summary'
    PARTITION BY RANGE(`stat_date`)
    (PARTITION p202601 VALUES [('2026-01-01'), ('2026-02-01')))
    DISTRIBUTED BY HASH(`account_id`) BUCKETS 10
    PROPERTIES ("replication_allocation" = "tag.location.default: 1");
    """
    parsed = parse_doris_create_table(doris_unique)
    assert parsed.table_name == "daily_campaign_metrics"
    assert parsed.storage_model == "UNIQUE"
    assert parsed.primary_key == ("stat_date", "account_id", "country_code")
    assert parsed.partition_column == "stat_date"
    assert parsed.partition_format == "date"
    assert parsed.table_comment == "Daily campaign summary"
    assert [c.column_name for c in parsed.columns] == [
        "stat_date",
        "account_id",
        "country_code",
        "spend_amount",
        "tag_ids",
    ]
    assert parsed.columns[0].is_nullable is False
    assert parsed.columns[2].is_nullable is True
    assert parsed.columns[3].data_type == "decimal(18, 4)"
    assert parsed.columns[4].data_type == "array<varchar(32)>"

    doris_agg = """
    CREATE TABLE `int_partition_rollup` (
      `dt` int NOT NULL,
      `channel` varchar(32) NULL,
      `clicks` bigint SUM DEFAULT "0"
    ) ENGINE=OLAP
    AGGREGATE KEY(`dt`, `channel`)
    AUTO PARTITION BY RANGE (date_trunc(`dt`, 'day')) ()
    DISTRIBUTED BY HASH(`channel`) BUCKETS 4;
    """
    parsed_agg = parse_doris_create_table(doris_agg)
    assert parsed_agg.storage_model == "AGGREGATE"
    assert parsed_agg.primary_key == ("dt", "channel")
    assert parsed_agg.partition_column == "dt"
    assert parsed_agg.partition_format == "int_yyyymmdd"

    doris_dup = """
    CREATE TABLE `event_stream_log` (
      `event_ts` datetime NOT NULL,
      `event_type` varchar(64) NOT NULL
    ) ENGINE=OLAP
    DUPLICATE KEY(`event_ts`, `event_type`)
    DISTRIBUTED BY HASH(`event_type`) BUCKETS 8;
    """
    parsed_dup = parse_doris_create_table(doris_dup)
    assert parsed_dup.storage_model == "DUPLICATE"
    assert parsed_dup.primary_key == ("event_ts", "event_type")
    assert parsed_dup.partition_column is None


def test_parse_mysql_create_table_primary_key_and_version_comment_partition() -> None:
    mysql_ddl = """
    CREATE TABLE `orders_daily` (
      `id` bigint unsigned NOT NULL AUTO_INCREMENT,
      `order_date` date NOT NULL COMMENT 'Order date',
      `region` varchar(32) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
      `amount` decimal(14,2) NOT NULL DEFAULT '0.00',
      PRIMARY KEY (`id`),
      UNIQUE KEY `uk_order_region` (`order_date`,`region`),
      KEY `idx_region` (`region`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Orders fact table'
    /*!50100 PARTITION BY RANGE (to_days(`order_date`))
    (PARTITION p2026 VALUES LESS THAN (740000)) */
    """
    parsed = parse_mysql_create_table(mysql_ddl)
    assert parsed.table_name == "orders_daily"
    assert parsed.storage_model == "INNODB"
    assert parsed.primary_key == ("id",)
    assert parsed.partition_column == "order_date"
    assert parsed.partition_format == "date"
    assert parsed.table_comment == "Orders fact table"
    assert [c.column_name for c in parsed.columns] == ["id", "order_date", "region", "amount"]
    assert parsed.columns[0].data_type == "bigint unsigned"


# ---------------------------------------------------------------------------
# 2. PII Matcher, strptime Date Verifier, Schema Fingerprint, Guardrail Spec
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pii_col",
    [
        "phone",
        "mobile",
        "user_phone",
        "phoneNumber",
        "email",
        "contact_email",
        "id_card",
        "id_card_no",
        "real_name",
        "customer_real_name",
        "ssn",
        "password",
        "user_password",
        "secret",
        "api_secret",
        "secret_file_name",
        "token",
        "access_token",
    ],
)
def test_pii_matcher_detects_tier1_sensitive_columns(pii_col: str) -> None:
    assert is_likely_pii_column(pii_col) is True


@pytest.mark.parametrize(
    "safe_col",
    [
        "no_email",
        "email_hash",
        "phone_sha256",
        "is_email_verified",
        "has_phone",
        "email_count",
        "username",
        "user_id",
        "hotel_id",
        "total_tokens",
        "campaign_name",
        "country_code",
    ],
)
def test_pii_matcher_avoids_false_positives(safe_col: str) -> None:
    assert is_likely_pii_column(safe_col) is False


def test_infer_date_format_strict_100_percent_verification() -> None:
    assert infer_date_format(["2026-01-01", "2026-12-31", None, ""]) == "%Y-%m-%d"
    assert infer_date_format(["20260101", 20260228]) == "%Y%m%d"
    assert infer_date_format(["2026/07/01", "2026/07/15"]) == "%Y/%m/%d"
    assert infer_date_format(["2026-07-01 08:30:00", "2026-07-02 23:59:59"]) == "%Y-%m-%d %H:%M:%S"
    # Strict rejections
    assert infer_date_format(["2026-01-01", "2026/01/02"]) is None
    assert infer_date_format(["2026-01-01", "not_a_date"]) is None
    assert infer_date_format(["2026-02-30"]) is None
    assert infer_date_format(["2026-1-5"]) is None
    assert infer_date_format(["12345678"]) is None
    assert infer_date_format([None, "  "]) is None


def test_schema_fingerprint_and_to_guardrail_spec_integrates_with_layer2() -> None:
    fp1 = compute_schema_fingerprint([("b_col", "BIGINT"), ("a_col", "VARCHAR(32)")])
    fp2 = compute_schema_fingerprint([("a_col", "varchar(32)"), ("b_col", "bigint")])
    fp3 = compute_schema_fingerprint([("a_col", "varchar(64)"), ("b_col", "bigint")])
    assert fp1 == fp2
    assert fp1 != fp3

    entry = TableCatalogEntry(
        id="tbl-1",
        datasource_id="ds-1",
        dialect="mysql",
        table_fqn="fact_sales",
        table_role="fact",
        primary_key=("order_id",),
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=31,
        required_filters=(RowFilter(column="is_deleted", op="eq", values=(0,)),),
        columns=(
            ColumnCatalogEntry(
                column_name="order_id",
                data_type="bigint",
                logical_type=LogicalDataType.DIMENSION,
                is_primary_key=True,
            ),
            ColumnCatalogEntry(
                column_name="stat_date",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
            ),
            ColumnCatalogEntry(
                column_name="revenue",
                data_type="decimal(14,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
            ColumnCatalogEntry(
                column_name="conversion_rate",
                data_type="double",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.NON_ADDITIVE,
            ),
            ColumnCatalogEntry(
                column_name="is_deleted",
                data_type="tinyint",
                logical_type=LogicalDataType.DIMENSION,
            ),
        ),
    )
    extra = (RowFilter(column="is_deleted", op="eq", values=(0,)),)
    spec = entry.to_guardrail_spec(extra_required_filters=extra)
    assert spec.table_fqn == "fact_sales"
    assert spec.primary_key == ("order_id",)
    assert spec.partition_column == "stat_date"
    assert spec.column_additivity == {
        "revenue": Additivity.ADDITIVE,
        "conversion_rate": Additivity.NON_ADDITIVE,
    }
    assert spec.time_columns == frozenset({"stat_date"})
    assert len(spec.required_filters) == 1

    # End-to-end check against real Layer 2 SQL AST guardrails (non_additive AVG must be blocked!)
    user = UserContext(
        user_id="analyst-1",
        dept_id="bi",
        table_grants={
            "fact_sales": TableGrant(
                allowed_columns=frozenset(
                    {"order_id", "stat_date", "revenue", "conversion_rate", "is_deleted"}
                )
            )
        },
    )
    ctx = GuardrailContext(
        dialect="mysql",
        user_context=user,
        visible_tables=frozenset({"fact_sales"}),
        table_specs={"fact_sales": spec},
    )
    good = validate_and_rewrite_sql(
        "SELECT SUM(revenue) AS rev FROM fact_sales "
        "WHERE stat_date BETWEEN '2026-01-01' AND '2026-01-07' AND is_deleted = 0",
        ctx,
    )
    assert "fact_sales" in good.referenced_tables
    with pytest.raises(RecoverableToolError) as exc_add:
        validate_and_rewrite_sql(
            "SELECT AVG(conversion_rate) FROM fact_sales "
            "WHERE stat_date BETWEEN '2026-01-01' AND '2026-01-07' AND is_deleted = 0",
            ctx,
        )
    assert exc_add.value.code == "NON_ADDITIVE_AGGREGATION"


# ---------------------------------------------------------------------------
# 3. SemanticDrafter + Sampling Circuit Breaker (3 consecutive timeouts)
# ---------------------------------------------------------------------------


class _FakeWarehouseAdapter:
    def __init__(
        self,
        *,
        dialect: str = "doris",
        ddls: dict[str, str] | None = None,
        sample_rows: dict[str, list[dict[str, Any]]] | None = None,
        timeout_tables: set[str] | None = None,
        expose_show_create: bool = True,
    ) -> None:
        self._dialect = dialect
        self._ddls = ddls or {}
        self._sample_rows = sample_rows or {}
        self._timeout_tables = timeout_tables or set()
        self.executed_sql: list[str] = []
        if not expose_show_create:
            # Remove show_create_table from this instance to exercise information_schema fallback.
            self.show_create_table = None  # type: ignore[assignment]

    @property
    def dialect(self) -> str:
        return self._dialect

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        return CostCheckResult(allowed=True, dialect=self._dialect, summary="ok")

    async def show_create_table(self, table_fqn: str) -> str:
        return self._ddls[table_fqn]

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        self.executed_sql.append(sql)
        if "information_schema.tables" in sql:
            rows = [
                {"table_name": name, "table_rows": 1000, "table_comment": f"Comment {name}"}
                for name in sorted(self._ddls)
            ]
            return RawQueryResult(columns=("table_name", "table_rows", "table_comment"), rows=rows)
        if "information_schema.columns" in sql:
            rows = [
                {
                    "column_name": "id",
                    "column_type": "bigint",
                    "data_type": "bigint",
                    "is_nullable": "NO",
                    "column_key": "PRI",
                    "column_comment": "pk",
                    "ordinal_position": 1,
                },
                {
                    "column_name": "region",
                    "column_type": "varchar(16)",
                    "data_type": "varchar",
                    "is_nullable": "YES",
                    "column_key": "",
                    "column_comment": "region",
                    "ordinal_position": 2,
                },
            ]
            return RawQueryResult(columns=tuple(rows[0].keys()), rows=rows)
        if "information_schema.partitions" in sql:
            return RawQueryResult(columns=("partition_expression",), rows=[])
        for table_name in self._timeout_tables:
            if f"`{table_name}`" in sql:
                raise RecoverableToolError("WAREHOUSE_QUERY_TIMEOUT", f"timeout on {table_name}")
        for table_name, rows in self._sample_rows.items():
            if f"`{table_name}`" in sql:
                cols = tuple(rows[0].keys()) if rows else ()
                return RawQueryResult(columns=cols, rows=rows)
        return RawQueryResult(columns=(), rows=[])


async def test_semantic_drafter_profiles_non_pii_and_emits_anchors() -> None:
    ddl = """
    CREATE TABLE `user_events` (
      `id` bigint NOT NULL,
      `event_dt` varchar(16) NOT NULL,
      `country` varchar(16) NOT NULL,
      `user_email` varchar(128) NULL,
      `request_uuid` varchar(64) NOT NULL,
      `amount` decimal(12, 2) NOT NULL,
      PRIMARY KEY (`id`)
    ) ENGINE=InnoDB;
    """
    sample_rows = [
        {
            "event_dt": "2026-08-01",
            "country": "US" if i < 6 else "JP",
            "request_uuid": f"uuid-{i}",
            "amount": 10.5,
        }
        for i in range(10)
    ]
    adapter = _FakeWarehouseAdapter(
        dialect="mysql",
        ddls={"user_events": ddl},
        sample_rows={"user_events": sample_rows},
    )
    drafter = SemanticDrafter(adapter, datasource_id="ds-mysql", dialect="mysql")
    result = await drafter.draft_tables()

    assert result.sampling_circuit_opened is False
    assert result.errors == ()
    assert len(result.tables) == 1
    tbl = result.tables[0]
    assert tbl.status == "draft"
    assert tbl.schema_fingerprint != ""
    col_map = {c.column_name: c for c in tbl.columns}
    assert col_map["user_email"].is_pii is True
    assert col_map["user_email"].is_forbidden is True
    assert col_map["event_dt"].date_format == "%Y-%m-%d"
    assert col_map["event_dt"].is_time_column is True
    assert col_map["country"].distinct_ratio == 0.2
    # PII column and single-col PK MUST NOT appear in sampling SELECT!
    sample_queries = [sql for sql in adapter.executed_sql if "FROM `user_events`" in sql]
    assert len(sample_queries) == 1
    assert "`user_email`" not in sample_queries[0]
    assert "`id`" not in sample_queries[0]
    # Low-cardinality 'country' emits value_anchors; high-cardinality 'request_uuid' does not.
    anchor_cols = {(a.column_name, a.raw_value) for a in result.anchors}
    assert ("country", "US") in anchor_cols
    assert ("country", "JP") in anchor_cols
    assert all(a.column_name != "request_uuid" for a in result.anchors)


async def test_semantic_drafter_circuit_breaker_opens_after_3_consecutive_timeouts() -> None:
    ddls = {
        f"t_{i}": (
            f"CREATE TABLE `t_{i}` (`id` bigint NOT NULL, `region` varchar(16) NULL) "
            "ENGINE=OLAP DUPLICATE KEY(`id`) DISTRIBUTED BY HASH(`id`) BUCKETS 2;"
        )
        for i in range(1, 6)
    }
    adapter = _FakeWarehouseAdapter(
        dialect="doris",
        ddls=ddls,
        timeout_tables={"t_1", "t_2", "t_3", "t_4", "t_5"},
    )
    drafter = SemanticDrafter(
        adapter, datasource_id="ds-doris", dialect="doris", max_consecutive_timeouts=3
    )
    result = await drafter.draft_tables(["t_1", "t_2", "t_3", "t_4", "t_5"])

    assert result.sampling_circuit_opened is True
    assert len(result.tables) == 5  # Schemas still drafted even after sampling stopped!
    assert len(result.errors) == 3
    sample_queries = [sql for sql in adapter.executed_sql if "LIMIT 1000" in sql]
    assert len(sample_queries) == 3  # Stopped sampling t_4 and t_5 after 3 consecutive timeouts!


async def test_semantic_drafter_falls_back_to_information_schema_without_show_create() -> None:
    class _InfoSchemaOnlyAdapter:
        dialect = "mysql"

        async def ping(self) -> bool:
            return True

        async def check_cost(self, sql: str) -> CostCheckResult:
            return CostCheckResult(allowed=True, dialect="mysql", summary="ok")

        async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
            if "information_schema.columns" in sql:
                return RawQueryResult(
                    columns=(
                        "column_name",
                        "column_type",
                        "data_type",
                        "is_nullable",
                        "column_key",
                        "column_comment",
                        "ordinal_position",
                    ),
                    rows=[
                        {
                            "column_name": "id",
                            "column_type": "bigint",
                            "data_type": "bigint",
                            "is_nullable": "NO",
                            "column_key": "PRI",
                            "column_comment": "",
                            "ordinal_position": 1,
                        },
                        {
                            "column_name": "status",
                            "column_type": "varchar(16)",
                            "data_type": "varchar",
                            "is_nullable": "NO",
                            "column_key": "",
                            "column_comment": "",
                            "ordinal_position": 2,
                        },
                    ],
                )
            if "information_schema.partitions" in sql:
                return RawQueryResult(columns=("partition_expression",), rows=[])
            return RawQueryResult(
                columns=("status",),
                rows=[{"status": "active"} for _ in range(5)],
            )

    drafter = SemanticDrafter(
        cast(WarehouseAdapter, _InfoSchemaOnlyAdapter()), datasource_id="ds-fb", dialect="mysql"
    )
    res = await drafter.draft_tables(["dim_status"])
    assert len(res.tables) == 1
    assert res.tables[0].primary_key == ("id",)
    assert any(a.raw_value == "active" for a in res.anchors)


# ---------------------------------------------------------------------------
# 4. SemanticStore: Certification Preservation, Schema Drift, YAML Round-Trip
# ---------------------------------------------------------------------------


async def test_semantic_store_preserves_certified_and_flags_drift() -> None:
    pg = _FakePgEngine()
    store = SemanticStore(cast(AsyncEngine, pg))

    bundle = SemanticBundle(
        tables=(
            TableCatalogEntry(
                id="tbl-sales",
                datasource_id="ds-1",
                dialect="mysql",
                table_fqn="sales_daily",
                display_name="Daily Sales",
                description="Certified daily sales ledger",
                table_role="fact",
                partition_column="stat_date",
                schema_fingerprint=compute_schema_fingerprint(
                    [("stat_date", "date"), ("amount", "decimal(12,2)")]
                ),
                status="draft",
                columns=(
                    ColumnCatalogEntry(
                        id="col-1",
                        column_name="stat_date",
                        data_type="date",
                        logical_type=LogicalDataType.TEMPORAL,
                        is_partition_key=True,
                        is_time_column=True,
                        ordinal_position=1,
                    ),
                    ColumnCatalogEntry(
                        id="col-2",
                        column_name="amount",
                        data_type="decimal(12,2)",
                        logical_type=LogicalDataType.NUMERIC,
                        description="Certified net revenue amount",
                        additivity=Additivity.ADDITIVE,
                        ordinal_position=2,
                    ),
                ),
            ),
        ),
        metrics=(
            SemanticMetric(
                id="m-rev",
                name="net_revenue",
                display_name="Net Revenue",
                description="Total net revenue",
                expression="amount",
                additivity=Additivity.ADDITIVE,
                routes=(MetricRoute(table_fqn="sales_daily", priority=1),),
                status="draft",
            ),
        ),
    )
    imported = await store.import_bundle(bundle)
    assert imported["tables"] == 1
    assert imported["metrics"] == 1
    assert await store.certify_table("tbl-sales") is True
    assert await store.certify_metric("net_revenue") is True

    # Re-draft with SAME schema fingerprint preserves certified descriptions & status!
    same_draft_tbl = bundle.tables[0].model_copy(
        update={
            "description": "Auto drafted overwrite attempt",
            "status": "draft",
            "columns": (
                bundle.tables[0].columns[0],
                bundle.tables[0]
                .columns[1]
                .model_copy(
                    update={"description": "Raw draft overwrite", "additivity": Additivity.NONE}
                ),
            ),
        }
    )
    from datapilot.semantic.drafter import DraftResult

    res_same = await store.upsert_draft_result(DraftResult(tables=(same_draft_tbl,)))
    assert res_same["drifted_tables"] == 0
    exported_same = await store.export_bundle(datasource_id="ds-1")
    assert exported_same.tables[0].status == "certified"
    assert exported_same.tables[0].description == "Certified daily sales ledger"
    assert exported_same.tables[0].columns[1].description == "Certified net revenue amount"
    assert exported_same.tables[0].columns[1].additivity is Additivity.ADDITIVE

    # Re-drafting a certified table with a drifted fingerprint marks table & metric incompatible.
    drifted_draft_tbl = bundle.tables[0].model_copy(
        update={
            "description": "Drifted overwrite attempt",
            "schema_fingerprint": compute_schema_fingerprint(
                [("stat_date", "date"), ("amount", "bigint")]
            ),
            "status": "draft",
        }
    )
    res_drift = await store.upsert_draft_result(DraftResult(tables=(drifted_draft_tbl,)))
    assert res_drift["drifted_tables"] == 1
    exported_drift = await store.export_bundle(datasource_id="ds-1")
    assert exported_drift.tables[0].status == "incompatible"
    assert exported_drift.tables[0].description == "Certified daily sales ledger"
    assert exported_drift.metrics[0].status == "incompatible"

    # Re-certify and verify detect_schema_drift() flags table & dependent metric directly too.
    assert await store.certify_table("tbl-sales") is True
    assert await store.certify_metric("net_revenue") is True
    drifted, old_fp, new_fp = await store.detect_schema_drift(
        "tbl-sales", [("stat_date", "date"), ("amount", "double")]
    )
    assert drifted is True
    assert old_fp != new_fp
    exported_after = await store.export_bundle(datasource_id="ds-1")
    assert exported_after.tables[0].status == "incompatible"
    assert exported_after.metrics[0].status == "incompatible"

    # YAML import/export round-trip + embedding upsert
    yaml_text = await store.export_yaml(datasource_id="ds-1")
    assert "sales_daily" in yaml_text
    pg2 = _FakePgEngine()
    store2 = SemanticStore(cast(AsyncEngine, pg2))
    yaml_counts = await store2.import_yaml(yaml_text)
    assert yaml_counts["tables"] == 1
    assert yaml_counts["metrics"] == 1
    upserted = await store2.upsert_embeddings(
        [
            SemanticEmbeddingRecord(
                collection="table",
                asset_id="tbl-sales",
                model_name="embed-v1",
                dimensions=3,
                source_text="sales_daily revenue",
                embedding=(1.0, 0.0, 0.0),
            )
        ]
    )
    assert upserted == 1
    assert len(pg2.tables["semantic_embeddings"]) == 1


# ---------------------------------------------------------------------------
# 5. RRF Same-ID Helper + SemanticRetriever (3-way, No-Embed, Answerability)
# ---------------------------------------------------------------------------


def test_rrf_fuse_same_id_properties() -> None:
    fused = rrf_fuse([["t1", "t2", "t1"], ["t2", "t3"]], k=60, weights=[1.0, 1.5])
    scores = dict(fused)
    # t1 deduplicated inside channel 1 (rank 1 only)
    assert scores["t1"] == pytest.approx(1.0 / 61.0)
    assert scores["t2"] == pytest.approx(1.0 / 62.0 + 1.5 / 61.0)
    assert scores["t3"] == pytest.approx(1.5 / 62.0)
    assert [item[0] for item in fused] == ["t2", "t3", "t1"]

    with pytest.raises(ValueError):
        rrf_fuse([["a"]], k=0)
    with pytest.raises(ValueError):
        rrf_fuse([["a"]], weights=[1.0, 2.0])


class _FakeEmbedder:
    def __init__(self, *, configured: bool, vectors: dict[str, list[float]] | None = None) -> None:
        self._configured = configured
        self._vectors = vectors or {}
        self.calls: list[list[str]] = []

    @property
    def is_embed_configured(self) -> bool:
        return self._configured

    async def embed_if_configured(self, texts: Sequence[str]) -> list[list[float]] | None:
        self.calls.append(list(texts))
        if not self._configured:
            return None
        return [self._vectors.get(text, [0.0, 0.0, 1.0]) for text in texts]


async def _seed_retriever_catalog(pg: _FakePgEngine) -> None:
    store = SemanticStore(cast(AsyncEngine, pg))
    bundle = SemanticBundle(
        tables=(
            TableCatalogEntry(
                id="tbl-ads",
                datasource_id="ds-1",
                dialect="doris",
                table_fqn="campaign_country_daily",
                display_name="Campaign Daily",
                description="Daily campaign spend and clicks by country",
                table_role="fact",
                partition_column="stat_date",
                status="certified",
                columns=(
                    ColumnCatalogEntry(
                        id="col-ads-dt",
                        column_name="stat_date",
                        data_type="date",
                        logical_type=LogicalDataType.TEMPORAL,
                        is_partition_key=True,
                        is_time_column=True,
                        status="certified",
                    ),
                    ColumnCatalogEntry(
                        id="col-ads-country",
                        column_name="country_code",
                        data_type="varchar(8)",
                        logical_type=LogicalDataType.DIMENSION,
                        status="certified",
                    ),
                    ColumnCatalogEntry(
                        id="col-ads-spend",
                        column_name="spend",
                        data_type="decimal(14,2)",
                        logical_type=LogicalDataType.NUMERIC,
                        additivity=Additivity.ADDITIVE,
                        status="certified",
                    ),
                    ColumnCatalogEntry(
                        id="col-ads-status",
                        column_name="is_valid",
                        data_type="tinyint",
                        logical_type=LogicalDataType.DIMENSION,
                        status="certified",
                    ),
                ),
            ),
            TableCatalogEntry(
                id="tbl-orders",
                datasource_id="ds-1",
                dialect="mysql",
                table_fqn="subscription_orders",
                display_name="Subscription Orders",
                description="Paid subscription orders ledger",
                table_role="fact",
                partition_column="order_date",
                status="certified",
                columns=(
                    ColumnCatalogEntry(
                        id="col-ord-dt",
                        column_name="order_date",
                        data_type="date",
                        logical_type=LogicalDataType.TEMPORAL,
                        is_partition_key=True,
                        is_time_column=True,
                        status="certified",
                    ),
                    ColumnCatalogEntry(
                        id="col-ord-amt",
                        column_name="order_amount",
                        data_type="decimal(14,2)",
                        logical_type=LogicalDataType.NUMERIC,
                        status="certified",
                    ),
                ),
            ),
        ),
        terms=(
            SemanticTerm(
                id="term-roas",
                name="ROAS",
                display_name="Return on Ad Spend",
                description="Revenue divided by ad spend",
                synonyms=("广告回报率",),
                related_tables=("campaign_country_daily",),
                status="certified",
            ),
        ),
        metrics=(
            SemanticMetric(
                id="metric-spend",
                name="total_spend",
                display_name="Total Spend",
                description="Aggregated campaign advertising spend",
                synonyms=("广告花费",),
                expression="spend",
                additivity=Additivity.ADDITIVE,
                routes=(
                    MetricRoute(table_fqn="campaign_country_daily", priority=1),
                    MetricRoute(table_fqn="subscription_orders", priority=2),
                ),
                default_filters=(RowFilter(column="is_valid", op="eq", values=(1,)),),
                status="certified",
            ),
        ),
        rules=(
            BusinessRule(
                id="rule-delay",
                rule_key="reporting_delay",
                name="Reporting Delay Notice",
                rule_body="Exclude incomplete trailing day from WoW comparisons.",
                applies_to_tables=("campaign_country_daily",),
                status="active",
            ),
        ),
        events=(
            BusinessEvent(
                id="ev-promo",
                event_key="summer_sale_2026",
                title="Summer Sale Launch",
                start_time=datetime(2026, 7, 1, tzinfo=UTC),
                end_time=datetime(2026, 7, 10, tzinfo=UTC),
                affected_tables=("campaign_country_daily",),
                status="active",
            ),
            BusinessEvent(
                id="ev-winter",
                event_key="winter_sale_2026",
                title="Winter Sale",
                start_time=datetime(2026, 12, 1, tzinfo=UTC),
                end_time=datetime(2026, 12, 15, tzinfo=UTC),
                affected_tables=("campaign_country_daily",),
                status="active",
            ),
        ),
        value_anchors=(
            ValueAnchor(
                id="anc-br",
                table_id="tbl-ads",
                table_fqn="campaign_country_daily",
                column_name="country_code",
                raw_value="BR",
                display_label="Brazil",
                frequency=500,
            ),
        ),
        fewshots=(
            CertifiedFewShot(
                id="fs-1",
                question="Show total spend by country_code",
                sql="SELECT country_code, SUM(spend) FROM campaign_country_daily GROUP BY 1",
                dialect="doris",
                referenced_tables=("campaign_country_daily",),
                referenced_metrics=("total_spend",),
            ),
        ),
    )
    await store.import_bundle(bundle)
    await store.upsert_embeddings(
        [
            SemanticEmbeddingRecord(
                collection="column",
                asset_id="col-ads-spend",
                parent_table_id="tbl-ads",
                model_name="embed-test",
                dimensions=3,
                source_text="spend",
                embedding=(1.0, 0.0, 0.0),
            ),
            SemanticEmbeddingRecord(
                collection="metric",
                asset_id="metric-spend",
                model_name="embed-test",
                dimensions=3,
                source_text="total_spend",
                embedding=(1.0, 0.0, 0.0),
            ),
        ]
    )


async def test_retriever_no_embed_fallback_value_anchors_and_deterministic_expansion() -> None:
    pg = _FakePgEngine()
    await _seed_retriever_catalog(pg)

    # No-Embed mode (is_embed_configured=False) MUST emit catalog_directory when <= max_tables
    unconfigured = _FakeEmbedder(configured=False)
    retriever = SemanticRetriever(cast(AsyncEngine, pg), embedder=unconfigured)
    ctx = await retriever.retrieve_context(
        "Check BR total_spend during summer",
        datasource_id="ds-1",
        date_range=(datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 7, 7, tzinfo=UTC)),
        catalog_fallback_max_tables=50,
    )
    assert unconfigured.calls == []
    assert any(t.table_fqn == "campaign_country_daily" for t in ctx.tables)
    # Deterministic route expansion pulled subscription_orders from total_spend.routes[]
    assert any(t.table_fqn == "subscription_orders" for t in ctx.tables)
    assert "campaign_country_daily" in ctx.table_specs
    assert RowFilter(column="is_valid", op="eq", values=(1,)) in (
        ctx.table_specs["campaign_country_daily"].required_filters
    )
    assert any(a.raw_value == "BR" and a.column_name == "country_code" for a in ctx.value_anchors)
    assert [r.rule_key for r in ctx.rules] == ["reporting_delay"]
    assert [e.event_key for e in ctx.events] == ["summer_sale_2026"]
    assert len(ctx.catalog_directory) == 2
    assert any(line.startswith("campaign_country_daily:") for line in ctx.catalog_directory)

    # When catalog exceeds catalog_fallback_max_tables, omit catalog_directory
    ctx_big = await retriever.retrieve_context(
        "Check BR total_spend", datasource_id="ds-1", catalog_fallback_max_tables=1
    )
    assert ctx_big.catalog_directory == ()

    # With Embed enabled, column vector hits project via parent_table_id and omit catalog_directory.
    embedder = _FakeEmbedder(configured=True, vectors={"marketing outlay query": [1.0, 0.0, 0.0]})
    vec_retriever = SemanticRetriever(cast(AsyncEngine, pg), embedder=embedder)
    ctx_vec = await vec_retriever.retrieve_context("marketing outlay query", datasource_id="ds-1")
    assert ctx_vec.catalog_directory == ()
    assert ctx_vec.tables[0].table_fqn == "campaign_country_daily"
    assert ctx_vec.metrics[0].name == "total_spend"


async def test_check_answerable_full_partial_zero_anchor_rescue_and_fail_closed() -> None:
    pg = _FakePgEngine()
    await _seed_retriever_catalog(pg)
    retriever = SemanticRetriever(cast(AsyncEngine, pg))

    # 1. Full coverage with value_anchors literal rescue ("BR" is a stored dimension literal!)
    async def _extract_full(_q: str) -> list[str]:
        return ["total_spend", "BR", "ROAS"]

    res_full = await retriever.check_answerable(
        "BR ROAS and total_spend", entity_extractor=_extract_full
    )
    assert res_full.answerable is True
    assert res_full.coverage == 1.0
    assert res_full.covered_entities == ("total_spend", "BR", "ROAS")
    assert res_full.missing_entities == ()

    # 2. Partial coverage
    async def _extract_partial(_q: str) -> list[str]:
        return ["total_spend", "employee_payroll"]

    res_partial = await retriever.check_answerable(
        "compare spend vs payroll", entity_extractor=_extract_partial
    )
    assert res_partial.answerable is False
    assert res_partial.coverage == 0.5
    assert res_partial.covered_entities == ("total_spend",)
    assert res_partial.missing_entities == ("employee_payroll",)

    # 2b. Partial coverage passes when min_coverage is explicitly lowered to 0.5
    res_partial_relaxed = await retriever.check_answerable(
        "compare spend vs payroll",
        entity_extractor=_extract_partial,
        min_coverage=0.5,
    )
    assert res_partial_relaxed.answerable is True

    # 2c. Default deterministic fallback tokenizer works when entity_extractor is omitted
    res_default = await retriever.check_answerable("Check BR total_spend")
    assert res_default.answerable is True
    assert res_default.coverage == 1.0

    # 3. 0% coverage (unknown domain) refuses cleanly
    async def _extract_zero(_q: str) -> list[str]:
        return ["warehouse_forklift_mileage", "canteen_menu"]

    res_zero = await retriever.check_answerable("canteen menu", entity_extractor=_extract_zero)
    assert res_zero.answerable is False
    assert res_zero.coverage == 0.0
    assert res_zero.missing_entities == ("warehouse_forklift_mileage", "canteen_menu")

    # 4. Fail-Closed when entity_extractor raises (NEVER returns fake 1.0!)
    async def _broken_extractor(_q: str) -> list[str]:
        raise RuntimeError("LLM extractor unavailable")

    with pytest.raises(FailClosedError) as exc_fc:
        await retriever.check_answerable("any question", entity_extractor=_broken_extractor)
    assert exc_fc.value.code == "ANSWERABILITY_EXTRACTION_FAILED"


async def test_retriever_unspaced_chinese_case_insensitive_rules_and_stale_vector_guard() -> None:
    pg = _FakePgEngine()
    store = SemanticStore(cast(AsyncEngine, pg))
    await store.import_bundle(
        SemanticBundle(
            tables=(
                TableCatalogEntry(
                    id="tbl-perf",
                    datasource_id="ds-1",
                    dialect="doris",
                    table_fqn="campaign_perf_daily",
                    display_name="广告效果日表",
                    description="Daily ad performance",
                    status="certified",
                ),
                TableCatalogEntry(
                    id="tbl-drifted",
                    datasource_id="ds-1",
                    dialect="doris",
                    table_fqn="drifted_legacy_table",
                    description="Drifted legacy table",
                    status="incompatible",
                ),
            ),
            metrics=(
                SemanticMetric(
                    id="m-roas",
                    name="roas",
                    display_name="广告投入产出比",
                    description="Return on ad spend",
                    synonyms=("投入产出比", "广告回报率"),
                    routes=(MetricRoute(table_fqn="campaign_perf_daily", priority=1),),
                    status="certified",
                ),
                SemanticMetric(
                    id="m-old",
                    name="legacy_metric",
                    display_name="Legacy Metric",
                    status="deprecated",
                ),
            ),
            rules=(
                BusinessRule(
                    id="r-upper",
                    rule_key="upper_table_rule",
                    name="Uppercase Target Rule",
                    rule_body="Check uppercase table target matching.",
                    applies_to_tables=("CAMPAIGN_PERF_DAILY",),
                    status="active",
                ),
            ),
            events=(
                BusinessEvent(
                    id="e-upper",
                    event_key="upper_event",
                    title="Uppercase Target Event",
                    start_time=datetime(2026, 7, 1, tzinfo=UTC),
                    end_time=datetime(2026, 7, 10, tzinfo=UTC),
                    affected_tables=("CAMPAIGN_PERF_DAILY",),
                    status="active",
                ),
            ),
        )
    )
    await store.upsert_embeddings(
        [
            SemanticEmbeddingRecord(
                collection="table",
                asset_id="tbl-drifted",
                model_name="embed-test",
                dimensions=3,
                source_text="drifted legacy",
                embedding=(1.0, 0.0, 0.0),
            ),
            SemanticEmbeddingRecord(
                collection="metric",
                asset_id="m-old",
                model_name="embed-test",
                dimensions=3,
                source_text="legacy metric",
                embedding=(1.0, 0.0, 0.0),
            ),
            SemanticEmbeddingRecord(
                collection="metric",
                asset_id="m-roas",
                model_name="embed-test",
                dimensions=3,
                source_text="roas return on ad spend",
                embedding=(0.0, 1.0, 0.0),
            ),
        ]
    )

    # Finding #5 & #8: unspaced Chinese hits display_name/synonyms + case-insensitive targets.
    no_embed_retriever = SemanticRetriever(cast(AsyncEngine, pg))
    ctx = await no_embed_retriever.retrieve_context(
        "最近一周广告投入产出比怎么样",
        datasource_id="ds-1",
        date_range=(datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 7, 5, tzinfo=UTC)),
    )
    assert [m.name for m in ctx.metrics] == ["roas"]
    assert [r.rule_key for r in ctx.rules] == ["upper_table_rule"]
    assert [e.event_key for e in ctx.events] == ["upper_event"]
    metric_sqls = [sql for sql, _ in pg.executed if "FROM semantic_metrics" in sql]
    assert any(
        "strpos(" in sql and "display_name" in sql and "jsonb_array_elements_text(" in sql
        for sql in metric_sqls
    )

    # Finding #6: stale incompatible/deprecated embeddings MUST NOT rescue check_answerable
    embedder = _FakeEmbedder(
        configured=True,
        vectors={
            "obsolete_domain_concept": [1.0, 0.0, 0.0],
            "ad_return_efficiency": [0.0, 1.0, 0.0],
        },
    )
    vec_retriever = SemanticRetriever(cast(AsyncEngine, pg), embedder=embedder)

    async def _extract_stale(_q: str) -> list[str]:
        return ["obsolete_domain_concept"]

    res_stale = await vec_retriever.check_answerable("stale?", entity_extractor=_extract_stale)
    assert res_stale.answerable is False
    assert res_stale.coverage == 0.0

    # Active certified asset embedding within threshold still rescues legitimately
    async def _extract_active(_q: str) -> list[str]:
        return ["ad_return_efficiency"]

    res_active = await vec_retriever.check_answerable(
        "efficiency?", entity_extractor=_extract_active
    )
    assert res_active.answerable is True
    assert res_active.coverage == 1.0


async def test_semantic_drafter_captures_malformed_table_fqn_in_errors() -> None:
    good_ddl = (
        "CREATE TABLE `good_tbl` (`id` bigint NOT NULL, `code` varchar(16) NULL, "
        "PRIMARY KEY (`id`)) ENGINE=InnoDB;"
    )
    adapter = _FakeWarehouseAdapter(
        dialect="mysql",
        ddls={"good_tbl": good_ddl},
        sample_rows={"good_tbl": [{"code": "ok"}]},
    )
    drafter = SemanticDrafter(adapter, datasource_id="ds-mysql", dialect="mysql")
    res = await drafter.draft_tables(["bad; DROP TABLE users", "good_tbl"])
    assert len(res.tables) == 1
    assert res.tables[0].table_fqn == "good_tbl"
    assert any("bad; drop table users" in err.lower() for err in res.errors)


# ---------------------------------------------------------------------------
# 6. SkillRegistry: Built-in Templates, Priority Overlay & Anti-Script Security
# ---------------------------------------------------------------------------


async def test_skill_registry_loads_all_builtin_templates_cleanly() -> None:
    registry = SkillRegistry(REPO_SKILLS_ROOT)
    all_skills = await registry.list_skills()
    chart_keys = {s.skill_key for s in all_skills if s.kind is SkillKind.CHART}
    analysis_keys = {s.skill_key for s in all_skills if s.kind is SkillKind.ANALYSIS}

    assert chart_keys == {
        "attribution_waterfall",
        "cohort_retention_heatmap",
        "conversion_funnel",
        "dual_axis_spend_rate",
    }
    assert analysis_keys == {
        "anomaly_attribution_sop",
        "mix_shift_decomposition_sop",
        "period_comparison_sop",
    }
    for skill in all_skills:
        assert skill.scope is SkillScope.BUILTIN
        assert "tianji_bi" not in skill.content_markdown.lower()
        assert "google_ads_" not in skill.content_markdown.lower()


async def test_skill_registry_pg_priority_overlay_and_deactivation_fallback() -> None:
    pg = _FakePgEngine()
    registry = SkillRegistry(REPO_SKILLS_ROOT, engine=cast(AsyncEngine, pg))

    ent_skill = SkillDefinition(
        skill_key="period_comparison_sop",
        kind=SkillKind.ANALYSIS,
        scope=SkillScope.ENTERPRISE,
        name="Enterprise Period Comparison",
        content_markdown="Enterprise guidelines for WoW comparisons.",
        version=2,
    )
    dept_skill = SkillDefinition(
        skill_key="period_comparison_sop",
        kind=SkillKind.ANALYSIS,
        scope=SkillScope.DEPARTMENT,
        owner_id="growth",
        name="Growth Dept Period Comparison",
        content_markdown="Growth department WoW comparison guidelines.",
        version=3,
    )
    user_skill = SkillDefinition(
        skill_key="period_comparison_sop",
        kind=SkillKind.ANALYSIS,
        scope=SkillScope.USER,
        owner_id="alice",
        name="Alice Period Comparison",
        content_markdown="Alice personal WoW comparison checklist.",
        version=4,
    )
    await registry.save_pg_skill(ent_skill)
    await registry.save_pg_skill(dept_skill)
    await registry.save_pg_skill(user_skill)

    # Priority: user > department > enterprise > builtin
    for_alice = await registry.get_skill(
        "period_comparison_sop", user_id="alice", department_id="growth"
    )
    assert for_alice is not None and for_alice.scope is SkillScope.USER

    for_bob_growth = await registry.get_skill(
        "period_comparison_sop", user_id="bob", department_id="growth"
    )
    assert for_bob_growth is not None and for_bob_growth.scope is SkillScope.DEPARTMENT

    for_carol_other = await registry.get_skill(
        "period_comparison_sop", user_id="carol", department_id="finance"
    )
    assert for_carol_other is not None and for_carol_other.scope is SkillScope.ENTERPRISE

    # Deactivating user -> falls back to dept; deactivating dept + ent -> falls back to builtin.
    assert await registry.deactivate_pg_skill("period_comparison_sop", SkillScope.USER, "alice")
    after_user_off = await registry.get_skill(
        "period_comparison_sop", user_id="alice", department_id="growth"
    )
    assert after_user_off is not None and after_user_off.scope is SkillScope.DEPARTMENT

    assert await registry.deactivate_pg_skill(
        "period_comparison_sop", SkillScope.DEPARTMENT, "growth"
    )
    assert await registry.deactivate_pg_skill("period_comparison_sop", SkillScope.ENTERPRISE)
    back_to_builtin = await registry.get_skill(
        "period_comparison_sop", user_id="alice", department_id="growth"
    )
    assert back_to_builtin is not None and back_to_builtin.scope is SkillScope.BUILTIN


@pytest.mark.parametrize(
    "malicious_payload",
    [
        "<script>alert(1)</script>",
        "formatter: function(val) { return val + '%'; }",
        "function fmt(v) { return alert(v); }",
        "async function fmt(v) { return fetch(v); }",
        "function* gen() { yield 1; }",
        "label: (x) => x * 100",
        "javascript:alert(1)",
        "vbscript:msgbox(1)",
        "data:text/html,<h1>x</h1>",
        '<iframe src="https://evil.example"></iframe>',
        '<svg onload="alert(1)"></svg>',
        '<object data="evil.swf"></object>',
        '<embed src="evil.swf">',
        "<img src=x onerror=alert(1)>",
        "def hack(): return 1",
        "import os",
        "from pathlib import Path",
        "exec('print(1)')",
        "eval('1+1')",
        "__import__('os')",
        "subprocess.run(['ls'])",
        "os.system('id')",
        "```python\nprint(1)\n```",
        "```python3\nprint(1)\n```",
        "~~~python\nprint(1)\n~~~",
        "~~~js\nalert(1)\n~~~",
        "```powershell\nGet-ChildItem\n```",
    ],
)
def test_skill_definition_rejects_executable_js_and_python(malicious_payload: str) -> None:
    with pytest.raises(ValidationError):
        SkillDefinition(
            skill_key="bad_skill",
            kind=SkillKind.ANALYSIS,
            scope=SkillScope.ENTERPRISE,
            name="Bad Skill",
            content_markdown=malicious_payload,
        )
    with pytest.raises(ValidationError):
        SkillDefinition(
            skill_key="bad_cfg_skill",
            kind=SkillKind.ANALYSIS,
            scope=SkillScope.ENTERPRISE,
            name="Bad Config Skill",
            content_markdown="Safe body",
            config_json={"nested": {"hook": malicious_payload}},
        )


def test_skill_registry_rejects_malicious_disk_template(tmp_path: Path) -> None:
    charts_dir = tmp_path / "charts"
    charts_dir.mkdir(parents=True)
    (charts_dir / "xss_chart.md").write_text("# Bad\n<script>alert(1)</script>\n", encoding="utf-8")
    (charts_dir / "xss_chart.json").write_text(
        ChartTemplateConfig(chart_type=ChartType.BAR).model_dump_json(),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        SkillRegistry(tmp_path)
