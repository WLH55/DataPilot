"""Real-Parquet and ephemeral DuckDB unit tests (no fake mocks)."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from datapilot.core.contracts import Additivity, ColumnMeta, DataObjectMeta, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.duckdb_engine import DuckDBEngine
from datapilot.data.storage import ParquetStore


def test_parquet_store_write_read_zstd_and_type_inference(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_metrics_01",
        columns=("stat_date", "country", "cost", "ctr", "active_users", "is_paid"),
        rows=[
            {
                "stat_date": date(2026, 7, 1),
                "country": "US",
                "cost": Decimal("11907.52"),
                "ctr": 0.0119,
                "active_users": 420,
                "is_paid": True,
            },
            {
                "stat_date": date(2026, 7, 2),
                "country": "ID",
                "cost": Decimal("5200.00"),
                "ctr": 0.0235,
                "active_users": 310,
                "is_paid": False,
            },
        ],
        source_kind="warehouse",
        filter_signature="project_id=5",
        column_additivity={
            "cost": Additivity.ADDITIVE,
            "ctr": Additivity.NON_ADDITIVE,
            "active_users": Additivity.SEMI_ADDITIVE,
        },
    )

    assert meta.obj_id == "obj_metrics_01"
    assert meta.source_kind == "warehouse"
    assert meta.row_count == 2
    assert meta.filter_signature == "project_id=5"
    col_map = meta.column_map()
    assert col_map["stat_date"].data_type is LogicalDataType.TEMPORAL
    assert col_map["country"].data_type is LogicalDataType.DIMENSION
    assert col_map["cost"].data_type is LogicalDataType.NUMERIC
    assert col_map["cost"].additivity is Additivity.ADDITIVE
    assert col_map["ctr"].additivity is Additivity.NON_ADDITIVE
    assert col_map["active_users"].additivity is Additivity.SEMI_ADDITIVE
    assert col_map["is_paid"].data_type is LogicalDataType.BOOLEAN

    pq_meta = pq.read_metadata(meta.parquet_uri)
    assert pq_meta.row_group(0).column(0).compression == "ZSTD"

    rows = store.read_rows(meta)
    assert len(rows) == 2
    assert rows[0]["country"] == "US"
    assert rows[0]["cost"] == Decimal("11907.52")
    assert len(store.read_rows(meta, limit=1)) == 1

    # Valid file:// URI inside base_dir is also accepted.
    file_uri_meta = meta.model_copy(update={"parquet_uri": Path(meta.parquet_uri).as_uri()})
    assert len(store.read_rows(file_uri_meta)) == 2

    # Mixed Decimal + float numeric values coerce cleanly to NUMERIC.
    mixed_meta = store.write_rows(
        "obj_mixed_num",
        columns=("val",),
        rows=[{"val": Decimal("1.5")}, {"val": 2.5}],
        source_kind="warehouse",
    )
    assert mixed_meta.column_map()["val"].data_type is LogicalDataType.NUMERIC
    assert store.read_rows(mixed_meta) == [{"val": 1.5}, {"val": 2.5}]


def test_parquet_store_handles_empty_rows_and_validates_columns(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_empty",
        columns=("country", "cost"),
        rows=[],
        source_kind="warehouse",
        column_additivity={"cost": Additivity.ADDITIVE},
    )
    assert meta.row_count == 0
    assert meta.column_map()["cost"].data_type is LogicalDataType.NUMERIC
    assert meta.column_map()["cost"].additivity is Additivity.ADDITIVE
    assert store.read_rows(meta) == []

    # Case-insensitive column_additivity fallback works on both empty and populated tables.
    upper_empty = store.write_rows(
        "obj_upper_empty",
        columns=("COUNTRY", "COST"),
        rows=[],
        source_kind="warehouse",
        column_additivity={"cost": Additivity.ADDITIVE},
    )
    assert upper_empty.column_map()["COST"].data_type is LogicalDataType.NUMERIC
    assert upper_empty.column_map()["COST"].additivity is Additivity.ADDITIVE

    upper_populated = store.write_rows(
        "obj_upper_pop",
        columns=("COST", "CTR"),
        rows=[{"COST": 120.5, "CTR": 0.05}],
        source_kind="warehouse",
        column_additivity={"cost": Additivity.ADDITIVE, "ctr": Additivity.NON_ADDITIVE},
    )
    assert upper_populated.column_map()["COST"].additivity is Additivity.ADDITIVE
    assert upper_populated.column_map()["CTR"].additivity is Additivity.NON_ADDITIVE

    with pytest.raises(RecoverableToolError) as empty_exc:
        store.write_rows("obj_no_cols", columns=(), rows=[], source_kind="warehouse")
    assert empty_exc.value.code == "EMPTY_COLUMNS"

    with pytest.raises(RecoverableToolError) as dup_exc:
        store.write_rows("obj_dup_cols", columns=("a", "a"), rows=[], source_kind="warehouse")
    assert dup_exc.value.code == "DUPLICATE_COLUMNS"


def test_parquet_store_immutable_object_refuses_overwrite(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_immutable",
        columns=("id", "val"),
        rows=[{"id": 1, "val": 100}],
        source_kind="warehouse",
    )
    with pytest.raises(FailClosedError) as exc_info:
        store.write_rows(
            "obj_immutable",
            columns=("id", "val"),
            rows=[{"id": 2, "val": 999}],
            source_kind="warehouse",
        )
    assert exc_info.value.code == "IMMUTABLE_OBJECT_EXISTS"
    assert store.read_rows(meta) == [{"id": 1, "val": 100}]
    assert list(store.base_dir.glob("*.tmp")) == []


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "a\\b", ".hidden", "foo.parquet", ""])
def test_parquet_store_rejects_unsafe_obj_id(tmp_path: Path, bad_id: str) -> None:
    store = ParquetStore(tmp_path / "objects")
    with pytest.raises(FailClosedError) as exc_info:
        store.write_rows(bad_id, columns=("x",), rows=[{"x": 1}], source_kind="warehouse")
    assert exc_info.value.code == "PATH_TRAVERSAL_BLOCKED"


def test_parquet_store_blocks_path_traversal_and_outside_uris(tmp_path: Path) -> None:
    outside_store = ParquetStore(tmp_path / "outside")
    outside_meta = outside_store.write_rows(
        "secret", columns=("x",), rows=[{"x": 42}], source_kind="warehouse"
    )
    store = ParquetStore(tmp_path / "sandbox_root")
    col = (ColumnMeta(name="x", data_type=LogicalDataType.NUMERIC),)
    now = datetime.now(UTC)

    bad_uris = [
        "../outside/secret.parquet",
        "sub/../secret.parquet",
        outside_meta.parquet_uri,
        Path(outside_meta.parquet_uri).as_uri(),
        "http://example.com/secret.parquet",
        "file://remote-host/share/secret.parquet",
        str(store.base_dir / "not_parquet.txt"),
    ]
    for bad_uri in bad_uris:
        crafted = DataObjectMeta(
            obj_id="crafted",
            source_kind="warehouse",
            parquet_uri=bad_uri,
            columns=col,
            row_count=1,
            created_at=now,
        )
        with pytest.raises(FailClosedError) as exc_info:
            store.read_arrow_table(crafted)
        assert exc_info.value.code == "PATH_TRAVERSAL_BLOCKED"

    missing = DataObjectMeta(
        obj_id="missing_obj",
        source_kind="warehouse",
        parquet_uri=str(store.base_dir / "missing_obj.parquet"),
        columns=col,
        row_count=1,
        created_at=now,
    )
    with pytest.raises(FailClosedError) as missing_exc:
        store.read_arrow_table(missing)
    assert missing_exc.value.code == "PARQUET_OBJECT_NOT_FOUND"


def test_parquet_store_cleanup_expired_by_ttl(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    old_meta = store.write_rows("obj_old", columns=("x",), rows=[{"x": 1}], source_kind="warehouse")
    fresh_meta = store.write_rows(
        "obj_fresh", columns=("x",), rows=[{"x": 2}], source_kind="warehouse"
    )
    now = datetime.now(UTC)
    old_ts = (now - timedelta(hours=5)).timestamp()
    os.utime(old_meta.parquet_uri, (old_ts, old_ts))

    removed = store.cleanup_expired(ttl_hours=2.0, now=now)
    assert removed == 1
    assert not Path(old_meta.parquet_uri).exists()
    assert Path(fresh_meta.parquet_uri).exists()
    assert store.cleanup_expired(ttl_hours=2.0, now=now) == 0


def test_duckdb_engine_cross_source_join_and_lineage(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    obj_realtime = store.write_rows(
        "obj_realtime",
        columns=("project_id", "cost", "installs"),
        rows=[
            {"project_id": 5, "cost": 120.0, "installs": 60},
            {"project_id": 5, "cost": 80.0, "installs": 40},
            {"project_id": 8, "cost": 300.0, "installs": 100},
        ],
        source_kind="warehouse",
    )
    obj_projects = store.write_rows(
        "obj_projects",
        columns=("project_id", "project_name"),
        rows=[
            {"project_id": 5, "project_name": "Alpha"},
            {"project_id": 8, "project_name": "Beta"},
        ],
        source_kind="warehouse",
    )

    engine = DuckDBEngine(store, memory_limit="256MB", threads=2)
    joined = engine.run_sql(
        (
            "SELECT p.project_name, SUM(r.cost) AS total_cost, "
            "SUM(r.cost) / SUM(r.installs) AS cpi "
            "FROM obj_realtime AS r "
            "JOIN obj_projects AS p ON r.project_id = p.project_id "
            "GROUP BY p.project_name ORDER BY p.project_name"
        ),
        objects=[obj_realtime, obj_projects],
        output_obj_id="obj_joined",
        filter_signature="joined_projects",
        column_additivity={"total_cost": Additivity.ADDITIVE, "cpi": Additivity.NON_ADDITIVE},
    )

    assert joined.source_kind == "duckdb"
    assert joined.upstream_ids == ("obj_realtime", "obj_projects")
    assert joined.filter_signature == "joined_projects"
    assert joined.row_count == 2
    assert joined.column_map()["total_cost"].additivity is Additivity.ADDITIVE
    assert joined.column_map()["cpi"].additivity is Additivity.NON_ADDITIVE

    rows = store.read_rows(joined)
    assert rows == [
        {"project_name": "Alpha", "total_cost": 200.0, "cpi": 2.0},
        {"project_name": "Beta", "total_cost": 300.0, "cpi": 3.0},
    ]


def test_duckdb_engine_is_stateless_across_invocations(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    obj_a = store.write_rows("obj_a", columns=("v",), rows=[{"v": 10}], source_kind="warehouse")
    obj_b = store.write_rows("obj_b", columns=("v",), rows=[{"v": 20}], source_kind="warehouse")
    engine = DuckDBEngine(store)

    res1 = engine.run_sql("SELECT v FROM obj_a", objects=[obj_a], output_obj_id="obj_out_1")
    assert store.read_rows(res1) == [{"v": 10}]

    # obj_a was NOT passed in the second call; stateless engine must not retain prior views.
    assert not any(type(val).__name__ == "DuckDBPyConnection" for val in vars(engine).values())
    with pytest.raises(RecoverableToolError):
        engine.run_sql("SELECT v FROM obj_a", objects=[obj_b], output_obj_id="obj_out_2")

    # CTE query over allowed object succeeds cleanly.
    cte_res = engine.run_sql(
        "WITH doubled AS (SELECT v * 2 AS dv FROM obj_b) SELECT dv FROM doubled",
        objects=[obj_b],
        output_obj_id="obj_cte_out",
    )
    assert store.read_rows(cte_res) == [{"dv": 40}]
    assert cte_res.upstream_ids == ("obj_b",)


def test_duckdb_engine_blocks_external_files_writes_and_escaped_uris(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    obj_a = store.write_rows("obj_a", columns=("v",), rows=[{"v": 1}], source_kind="warehouse")
    engine = DuckDBEngine(store)

    for unsafe_sql in (
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT * FROM read_csv('local.csv')",
        "COPY obj_a TO 'dump.parquet' (FORMAT PARQUET)",
        "ATTACH 'evil.duckdb' AS evil",
    ):
        with pytest.raises(FailClosedError):
            engine.run_sql(unsafe_sql, objects=[obj_a], output_obj_id="obj_blocked")

    # Escaped URI in DataObjectMeta must be blocked before opening DuckDB.
    escaped_meta = DataObjectMeta(
        obj_id="escaped_obj",
        source_kind="warehouse",
        parquet_uri="../outside.parquet",
        columns=(ColumnMeta(name="v", data_type=LogicalDataType.NUMERIC),),
        row_count=1,
        created_at=datetime.now(UTC),
    )
    with pytest.raises(FailClosedError) as uri_exc:
        engine.run_sql(
            "SELECT v FROM escaped_obj", objects=[escaped_meta], output_obj_id="obj_escape_out"
        )
    assert uri_exc.value.code == "PATH_TRAVERSAL_BLOCKED"

    # Duplicate / case-colliding objects and runtime SQL errors map to RecoverableToolError.
    with pytest.raises(RecoverableToolError) as dup_exc:
        engine.run_sql("SELECT v FROM obj_a", objects=[obj_a, obj_a], output_obj_id="obj_dup")
    assert dup_exc.value.code == "DUPLICATE_DUCKDB_OBJECT"

    obj_a_upper = store.write_rows(
        "OBJ_A_CASE", columns=("v",), rows=[{"v": 2}], source_kind="warehouse"
    )
    obj_a_lower_meta = obj_a_upper.model_copy(update={"obj_id": "obj_a_case"})
    with pytest.raises(RecoverableToolError) as case_dup_exc:
        engine.run_sql(
            "SELECT v FROM obj_a_case",
            objects=[obj_a_upper, obj_a_lower_meta],
            output_obj_id="obj_case_dup",
        )
    assert case_dup_exc.value.code == "DUPLICATE_DUCKDB_OBJECT"

    with pytest.raises(RecoverableToolError) as exec_exc:
        engine.run_sql(
            "SELECT missing_col FROM obj_a", objects=[obj_a], output_obj_id="obj_bad_col"
        )
    assert exec_exc.value.code == "DUCKDB_EXECUTION_ERROR"
