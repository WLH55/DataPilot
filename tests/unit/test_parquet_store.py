"""Offline unit tests for LocalParquetStore, TTL cleanup, CLI cleanup, and direct invalidation."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest

from datapilot.api import cli as agent_cli
from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta
from datapilot.data.parquet_store import (
    SHANGHAI_TZ,
    LocalParquetStore,
    check_object_invalidation_reason,
    invalidate_and_cleanup_objects,
    validate_parquet_ids,
)


def _sample_cols() -> tuple[ColumnDisplayMeta, ...]:
    return (
        ColumnDisplayMeta(key="stat_date", display_name="日期", source_kind="column", lane="green"),
        ColumnDisplayMeta(
            key="created_ts", display_name="时间", source_kind="column", lane="green"
        ),
        ColumnDisplayMeta(
            key="cost",
            display_name="花费 (USD)",
            source_kind="metric",
            lane="green",
            unit="USD",
            additivity="additive",
        ),
        ColumnDisplayMeta(key="note", display_name="备注", source_kind="column", lane="green"),
    )


def test_atomic_zstd_write_roundtrip_types_and_zero_row_schema(tmp_path: Path) -> None:
    store = LocalParquetStore(tmp_path / "pq", ttl_hours=24)
    cols = _sample_cols()

    rows = [
        {
            "stat_date": date(2026, 6, 1),
            "created_ts": datetime(2026, 6, 1, 12, 30, 0, tzinfo=UTC),
            "cost": Decimal("10"),
            "note": "美区",
        },
        {
            "stat_date": date(2026, 6, 2),
            "created_ts": datetime(2026, 6, 2, 13, 45, 0, tzinfo=UTC),
            "cost": Decimal("123.456"),
            "note": None,
        },
    ]
    uri1 = store.write_rows("sess_alpha", "obj_1", rows, cols)
    assert uri1 == "sess_alpha/obj_1.parquet"
    assert store.exists("sess_alpha", "obj_1")

    # Verify Zstd compression in Parquet metadata.
    pq_file = tmp_path / "pq" / "sess_alpha" / "obj_1.parquet"
    meta = pq.read_metadata(pq_file)
    assert meta.num_rows == 2
    assert meta.row_group(0).column(0).compression == "ZSTD"

    # Verify full Decimal / date / datetime / None round-trip.
    read_back = store.read_rows("sess_alpha", "obj_1")
    assert len(read_back) == 2
    assert read_back[0]["stat_date"] == date(2026, 6, 1)
    assert read_back[0]["cost"] == Decimal("10.000")
    assert read_back[1]["cost"] == Decimal("123.456")
    assert read_back[1]["note"] is None

    # Verify 0-row table preserves column schema and registers cleanly in DuckDB.
    uri2 = store.write_rows("sess_alpha", "obj_2", [], cols)
    assert uri2 == "sess_alpha/obj_2.parquet"
    empty_tbl = store.read_table("sess_alpha", "obj_2")
    assert empty_tbl.column_names == ["stat_date", "created_ts", "cost", "note"]
    assert empty_tbl.num_rows == 0
    conn = duckdb.connect(":memory:")
    try:
        conn.register("obj_2", empty_tbl)
        assert conn.execute("SELECT stat_date, cost FROM obj_2").fetchall() == []
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("sid", "oid"),
    [
        ("../escape", "obj_1"),
        ("sess/sub", "obj_1"),
        ("sess\\sub", "obj_1"),
        ("", "obj_1"),
        ("sess_ok", "obj_0"),
        ("sess_ok", "../obj_1"),
        ("sess_ok", "obj_1.parquet"),
        ("sess;rm", "obj_1"),
    ],
)
def test_path_traversal_and_invalid_identifiers_rejected(
    tmp_path: Path, sid: str, oid: str
) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    with pytest.raises(ValueError):
        validate_parquet_ids(sid, oid)
    with pytest.raises(ValueError):
        store.write_rows(sid, oid, [], ())
    with pytest.raises(ValueError):
        store.exists(sid, oid)
    with pytest.raises(ValueError):
        store.read_table(sid, oid)


def test_ttl_sweep_and_cli_parquet_cleanup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = tmp_path / "pq"
    store = LocalParquetStore(base, ttl_hours=24, lazy_sweep_interval_sec=3600.0)
    cols = (ColumnDisplayMeta(key="v", display_name="值", source_kind="column", lane="green"),)
    store.write_rows("old_sess", "obj_1", [{"v": 1}], cols)
    store.write_rows("fresh_sess", "obj_1", [{"v": 2}], cols)

    old_file = base / "old_sess" / "obj_1.parquet"
    stale_tmp = base / "old_sess" / ".obj_2.deadbeef.tmp"
    stale_tmp.write_bytes(b"partial")

    old_ts = (datetime.now(UTC) - timedelta(hours=30)).timestamp()
    os.utime(old_file, (old_ts, old_ts))
    os.utime(stale_tmp, (old_ts, old_ts))

    rc = agent_cli.main(
        ["parquet-cleanup", "--parquet-dir", str(base), "--ttl-hours", "24", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["removed_files"] == 2
    assert not old_file.exists()
    assert not (base / "old_sess").exists()
    assert (base / "fresh_sess" / "obj_1.parquet").exists()


def test_deterministic_direct_invalidation_ttl_day_rollover_and_watermark(
    tmp_path: Path,
) -> None:
    store = LocalParquetStore(tmp_path / "pq")
    cols = (ColumnDisplayMeta(key="cost", display_name="花费", source_kind="column", lane="green"),)
    t_ref = "mysql_main:tianji_bi.ads_daily"

    for oid in ("obj_1", "obj_2", "obj_3", "obj_4"):
        store.write_rows("s1", oid, [{"cost": 10}], cols)

    # 2026-06-15 23:55 Asia/Shanghai -> 2026-06-16 00:05 Asia/Shanghai (only 10 min, next day!)
    t_before_midnight = datetime(2026, 6, 15, 23, 55, tzinfo=SHANGHAI_TZ).astimezone(UTC)
    t_after_midnight = datetime(2026, 6, 16, 0, 5, tzinfo=SHANGHAI_TZ).astimezone(UTC)

    obj_ttl = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT 1",
        columns=cols,
        row_count=1,
        referenced_tables=(t_ref,),
        watermark_snapshot={t_ref: "2026-06-14"},
        created_at=t_after_midnight - timedelta(hours=25),
        expires_at=t_after_midnight - timedelta(hours=1),
    )
    obj_rollover = DataObjectMeta(
        obj_id="obj_2",
        sql="SELECT 1",
        columns=cols,
        row_count=1,
        referenced_tables=(t_ref,),
        watermark_snapshot={t_ref: "2026-06-14"},
        created_at=t_before_midnight,
        expires_at=t_before_midnight + timedelta(hours=24),
    )
    obj_wm = DataObjectMeta(
        obj_id="obj_3",
        sql="SELECT 1",
        columns=cols,
        row_count=1,
        referenced_tables=(t_ref,),
        watermark_snapshot={t_ref: "2026-06-14"},
        created_at=t_after_midnight - timedelta(minutes=2),
        expires_at=t_after_midnight + timedelta(hours=24),
    )
    obj_valid = DataObjectMeta(
        obj_id="obj_4",
        sql="SELECT 1",
        columns=cols,
        row_count=1,
        referenced_tables=(t_ref,),
        watermark_snapshot={t_ref: "2026-06-15"},
        created_at=t_after_midnight - timedelta(minutes=2),
        expires_at=t_after_midnight + timedelta(hours=24),
    )

    assert (
        check_object_invalidation_reason(
            obj_ttl, current_watermarks={t_ref: "2026-06-14"}, now_utc=t_after_midnight
        )
        == "ttl_expired"
    )
    assert (
        check_object_invalidation_reason(
            obj_rollover, current_watermarks={t_ref: "2026-06-14"}, now_utc=t_after_midnight
        )
        == "natural_day_rollover"
    )
    assert (
        check_object_invalidation_reason(
            obj_wm, current_watermarks={t_ref: "2026-06-15"}, now_utc=t_after_midnight
        )
        == f"watermark_changed:{t_ref}"
    )
    assert (
        check_object_invalidation_reason(
            obj_valid, current_watermarks={t_ref: "2026-06-15"}, now_utc=t_after_midnight
        )
        is None
    )

    updated, newly_inv, reasons = invalidate_and_cleanup_objects(
        "s1",
        [obj_ttl, obj_rollover, obj_wm, obj_valid],
        parquet_store=store,
        current_watermarks={t_ref: "2026-06-15"},
        now_utc=t_after_midnight,
    )
    assert newly_inv == ["obj_1", "obj_2", "obj_3"]
    assert set(reasons.keys()) == {"obj_1", "obj_2", "obj_3"}
    assert not store.exists("s1", "obj_1")
    assert not store.exists("s1", "obj_2")
    assert not store.exists("s1", "obj_3")
    assert store.exists("s1", "obj_4")
    assert updated[3].invalidated_at is None
    assert all(m.invalidated_at == t_after_midnight for m in updated[:3])
