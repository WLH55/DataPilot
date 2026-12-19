"""Layer 2 data execution package: AST guardrails, adapters, Parquet, DuckDB, and post-gates."""

from datapilot.data.adapters import (
    BaseWarehouseAdapter,
    CostCheckResult,
    DorisAdapter,
    MySQLAdapter,
    RawQueryResult,
    WarehouseAdapter,
    WarehouseConnectionConfig,
    map_warehouse_error,
)
from datapilot.data.duckdb_engine import DuckDBEngine
from datapilot.data.executor import (
    DataExecutor,
    DuckDBExecutionResult,
    WarehouseExecutionResult,
)
from datapilot.data.guardrails import (
    GuardrailContext,
    GuardrailResult,
    SqlCacheEntry,
    TableGuardrailSpec,
    build_sql_cache_key,
    validate_and_rewrite_sql,
    validate_cached_sql,
    validate_duckdb_sql,
)
from datapilot.data.post_gates import (
    DualOutputPreview,
    NumberEvidence,
    NumberGroundingReport,
    ZeroRowProbeResult,
    ZeroRowProbeSpec,
    build_dual_output,
    build_zero_row_probes,
    check_select_null_cheat,
    format_grounded_fallback_summary,
    verify_answer_numbers,
)
from datapilot.data.storage import ParquetStore

__all__ = [
    "BaseWarehouseAdapter",
    "CostCheckResult",
    "DataExecutor",
    "DorisAdapter",
    "DualOutputPreview",
    "DuckDBEngine",
    "DuckDBExecutionResult",
    "GuardrailContext",
    "GuardrailResult",
    "MySQLAdapter",
    "NumberEvidence",
    "NumberGroundingReport",
    "ParquetStore",
    "RawQueryResult",
    "SqlCacheEntry",
    "TableGuardrailSpec",
    "WarehouseAdapter",
    "WarehouseConnectionConfig",
    "WarehouseExecutionResult",
    "ZeroRowProbeResult",
    "ZeroRowProbeSpec",
    "build_dual_output",
    "build_sql_cache_key",
    "build_zero_row_probes",
    "check_select_null_cheat",
    "format_grounded_fallback_summary",
    "map_warehouse_error",
    "validate_and_rewrite_sql",
    "validate_cached_sql",
    "validate_duckdb_sql",
    "verify_answer_numbers",
]
