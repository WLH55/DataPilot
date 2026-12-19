"""Stateless ephemeral in-memory DuckDB engine for cross-source secondary analytics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import duckdb

from datapilot.core.contracts import Additivity, DataObjectMeta
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.guardrails import validate_duckdb_sql
from datapilot.data.storage import ParquetStore


class DuckDBEngine:
    """Executes read-only DuckDB SQL in a fresh :memory: instance with external access disabled."""

    def __init__(
        self,
        store: ParquetStore,
        memory_limit: str = "512MB",
        threads: int = 2,
    ) -> None:
        clean_limit = memory_limit.strip()
        if not clean_limit:
            raise ValueError("memory_limit must be non-empty.")
        if threads < 1:
            raise ValueError("threads must be >= 1.")
        self._store = store
        self._memory_limit = clean_limit
        self._threads = threads

    def run_sql(
        self,
        sql: str,
        objects: Sequence[DataObjectMeta],
        *,
        output_obj_id: str,
        filter_signature: str = "",
        column_additivity: Mapping[str, Additivity] | None = None,
    ) -> DataObjectMeta:
        obj_ids = tuple(obj.obj_id for obj in objects)
        if len({oid.lower() for oid in obj_ids}) != len(obj_ids):
            raise RecoverableToolError(
                "DUPLICATE_DUCKDB_OBJECT", "Duplicate DataObjectMeta obj_id passed to DuckDB."
            )
        safe_sql = validate_duckdb_sql(sql, frozenset(obj_ids))
        tables = [(obj.obj_id, self._store.read_arrow_table(obj)) for obj in objects]
        conn = duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "memory_limit": self._memory_limit,
                "threads": str(self._threads),
            },
        )
        try:
            for obj_id, arrow_table in tables:
                conn.register(obj_id, arrow_table)
            result_table = conn.sql(safe_sql).to_arrow_table()
        except duckdb.PermissionException as exc:
            raise FailClosedError(
                "DUCKDB_PERMISSION_DENIED", f"DuckDB blocked disallowed operation: {exc}"
            ) from exc
        except duckdb.Error as exc:
            raise RecoverableToolError(
                "DUCKDB_EXECUTION_ERROR", f"DuckDB query execution failed: {exc}"
            ) from exc
        finally:
            conn.close()
        return self._store.write_arrow_table(
            output_obj_id,
            result_table,
            source_kind="duckdb",
            upstream_ids=obj_ids,
            filter_signature=filter_signature,
            column_additivity=column_additivity,
        )
