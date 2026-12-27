"""Pluggable read-only warehouse adapters for Apache Doris and MySQL."""

from __future__ import annotations

from datapilot.data.adapters.base import (
    ConnectionFactory,
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    DatasourceOptions,
    KeyModel,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
    WarehouseEngine,
    escape_like_prefix,
    has_executable_comment_or_hint,
    quote_backtick,
    validate_readonly_view_sql,
    validate_sql_identifier,
    validate_table_filter,
)
from datapilot.data.adapters.doris import (
    DorisAdapter,
    ParsedDorisDdl,
    evaluate_doris_explain_plan,
    parse_doris_create_table,
)
from datapilot.data.adapters.mysql import (
    MySQLAdapter,
    evaluate_mysql_explain_json,
    parse_mysql_partition_column,
)

__all__ = [
    "ConnectionFactory",
    "CostCheckConfig",
    "CostCheckResult",
    "DatasourceConnectionConfig",
    "DatasourceOptions",
    "DorisAdapter",
    "KeyModel",
    "MySQLAdapter",
    "ParsedDorisDdl",
    "PhysicalColumnInfo",
    "PhysicalTableSchema",
    "WarehouseAdapter",
    "WarehouseEngine",
    "create_warehouse_adapter",
    "escape_like_prefix",
    "evaluate_doris_explain_plan",
    "evaluate_mysql_explain_json",
    "has_executable_comment_or_hint",
    "parse_doris_create_table",
    "parse_mysql_partition_column",
    "quote_backtick",
    "validate_readonly_view_sql",
    "validate_sql_identifier",
    "validate_table_filter",
]


def create_warehouse_adapter(
    config: DatasourceConnectionConfig,
    *,
    connect_fn: ConnectionFactory | None = None,
) -> WarehouseAdapter:
    """Instantiate the engine-specific read-only adapter for a datasource config."""
    if config.engine == "doris":
        return DorisAdapter(config, connect_fn=connect_fn)
    if config.engine == "mysql":
        return MySQLAdapter(config, connect_fn=connect_fn)
    raise ValueError(f"不支持的数据源引擎: {config.engine!r}")
