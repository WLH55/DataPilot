"""Offline L1 unit tests for minimal DataObject lineage tracking."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import Additivity, ColumnMeta, DataObjectMeta, LogicalDataType
from datapilot.memory import LineageManager, LineageStatus


def _make_meta(
    obj_id: str,
    *,
    upstream_ids: tuple[str, ...] = (),
    created_at: datetime | None = None,
    filter_signature: str = "",
) -> DataObjectMeta:
    ts = created_at or datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    return DataObjectMeta(
        obj_id=obj_id,
        source_kind="duckdb" if upstream_ids else "warehouse",
        upstream_ids=upstream_ids,
        filter_signature=filter_signature,
        parquet_uri=f"/tmp/datapilot/{obj_id}.parquet",
        columns=(
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(
                name="revenue",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
        ),
        row_count=42,
        created_at=ts,
    )


class _StubMappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def one(self) -> dict[str, Any]:
        return self._rows[0]

    def one_or_none(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _StubResult:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> _StubMappingsResult:
        return _StubMappingsResult(self._rows)


class _StubAsyncConnection:
    def __init__(self, engine: _StubAsyncEngine) -> None:
        self._engine = engine

    async def execute(self, stmt: Any, params: Mapping[str, Any] | None = None) -> _StubResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        bound = dict(compiled.params)
        if params:
            bound.update(params)
        self._engine.executed.append((str(compiled), bound))
        return self._engine.next_results.pop(0)


class _StubAsyncEngine:
    def __init__(self, results: list[_StubResult] | None = None) -> None:
        self.next_results: list[_StubResult] = list(results or [])
        self.executed: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield _StubAsyncConnection(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield _StubAsyncConnection(self)


async def test_lineage_manager_in_memory_record_get_and_list() -> None:
    with pytest.raises(ValueError, match="default_ttl_hours"):
        LineageManager(default_ttl_hours=0)

    manager = LineageManager(default_ttl_hours=24)
    t0 = datetime(2026, 5, 10, 8, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="ttl_hours"):
        await manager.record_object(
            _make_meta("bad_ttl", created_at=t0), session_id="s1", ttl_hours=0
        )

    rec1 = await manager.record_object(
        _make_meta("obj_1", created_at=t0), session_id="s1", user_id="u1"
    )
    rec2 = await manager.record_object(
        _make_meta("obj_2", created_at=t0 + timedelta(minutes=1)),
        session_id="s1",
        user_id="u1",
        ttl_hours=6,
    )
    await manager.record_object(
        _make_meta("obj_other", created_at=t0), session_id="s2", user_id="u2"
    )

    assert rec1.expires_at == t0 + timedelta(hours=24)
    assert rec2.expires_at == t0 + timedelta(minutes=1, hours=6)
    assert rec1.status is LineageStatus.ACTIVE

    assert await manager.get_object("s1", "obj_1") == rec1
    assert await manager.get_object("s2", "obj_1") is None
    assert await manager.get_object("s1", "missing") is None

    s1_objects = await manager.list_session_objects("s1")
    assert [rec.meta.obj_id for rec in s1_objects] == ["obj_1", "obj_2"]


async def test_lineage_manager_pg_core_sql_compilation() -> None:
    t0 = datetime(2026, 5, 10, 8, 0, tzinfo=UTC)
    row_obj1 = {
        "obj_id": "obj_1",
        "session_id": "s1",
        "user_id": "u1",
        "source_kind": "warehouse",
        "upstream_ids": [],
        "filter_signature": "dt>=2026-05-01",
        "parquet_uri": "/tmp/datapilot/obj_1.parquet",
        "columns_json": [
            {"name": "dt", "data_type": "temporal", "additivity": "none"},
            {"name": "revenue", "data_type": "numeric", "additivity": "additive"},
        ],
        "row_count": 42,
        "status": "active",
        "stale_reason": None,
        "created_at": t0,
        "expires_at": t0 + timedelta(hours=24),
    }

    stub = _StubAsyncEngine(
        [
            _StubResult(rows=[row_obj1]),  # record_object upsert
            _StubResult(rows=[row_obj1]),  # get_object
            _StubResult(rows=[row_obj1]),  # list_session_objects
        ]
    )
    manager = LineageManager(cast(AsyncEngine, stub), default_ttl_hours=24)

    saved = await manager.record_object(
        _make_meta("obj_1", created_at=t0, filter_signature="dt>=2026-05-01"),
        session_id="s1",
        user_id="u1",
    )
    assert saved.meta.obj_id == "obj_1"
    assert "ON CONFLICT (obj_id) DO UPDATE" in stub.executed[0][0]

    fetched = await manager.get_object("s1", "obj_1")
    assert fetched is not None and fetched.meta.obj_id == "obj_1"
    assert "SELECT data_objects.obj_id" in stub.executed[1][0]

    listed = await manager.list_session_objects("s1")
    assert [rec.meta.obj_id for rec in listed] == ["obj_1"]
