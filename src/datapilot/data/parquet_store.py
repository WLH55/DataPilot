"""Immutable Zstd Parquet storage, path-safety guards, TTL sweep, and direct invalidation."""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import pyarrow as pa
import pyarrow.parquet as pq

from datapilot.core.contracts import (
    SHANGHAI_TZ,
    ColumnDisplayMeta,
    DataObjectMeta,
    check_object_invalidation_reason,
)

logger = logging.getLogger(__name__)

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OBJ_ID_RE = re.compile(r"^obj_[1-9][0-9]*$")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

__all__ = [
    "LocalParquetStore",
    "OBJ_ID_RE",
    "ParquetStore",
    "SESSION_ID_RE",
    "SHANGHAI_TZ",
    "check_object_invalidation_reason",
    "invalidate_and_cleanup_objects",
    "validate_parquet_ids",
    "validate_session_id",
]


def validate_session_id(session_id: str) -> str:
    """Validate session_id against a strict allowlist to block path traversal."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        raise ValueError(f"非法 session_id: {session_id!r}（仅允许 1~64 位字母、数字、_、-）")
    return session_id


def validate_parquet_ids(session_id: str, obj_id: str) -> tuple[str, str]:
    """Validate (session_id, obj_id) strictly before touching any disk path."""
    sid = validate_session_id(session_id)
    if not isinstance(obj_id, str) or not OBJ_ID_RE.match(obj_id):
        raise ValueError(f"非法 obj_id: {obj_id!r}（仅允许 obj_<正整数>）")
    return sid, obj_id


def _build_arrow_column(vals: Sequence[Any]) -> pa.Array:
    non_null = [v for v in vals if v is not None]
    if not non_null:
        return pa.array([None] * len(vals), type=pa.null())

    if all(isinstance(v, bool) for v in non_null):
        return pa.array(vals, type=pa.bool_())

    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        if min(non_null) >= _INT64_MIN and max(non_null) <= _INT64_MAX:
            return pa.array(vals, type=pa.int64())
        return pa.array([float(v) if v is not None else None for v in vals], type=pa.float64())

    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        return pa.array([float(v) if v is not None else None for v in vals], type=pa.float64())

    if all(isinstance(v, (Decimal, int)) and not isinstance(v, bool) for v in non_null):
        decs: list[Decimal | None] = [
            (v if isinstance(v, Decimal) else Decimal(v)) if v is not None else None for v in vals
        ]
        finite_decs = [d for d in decs if d is not None]
        if all(d.is_finite() for d in finite_decs):
            max_scale = 0
            max_int_digits = 1
            for d in finite_decs:
                tup = d.as_tuple()
                exp_val = tup.exponent
                if not isinstance(exp_val, int):
                    continue
                scale = max(-exp_val, 0)
                total_digits = len(tup.digits)
                int_digits = max(total_digits + exp_val, 1)
                if scale > max_scale:
                    max_scale = scale
                if int_digits > max_int_digits:
                    max_int_digits = int_digits
            precision = max_int_digits + max_scale
            if 1 <= precision <= 38:
                quant = Decimal(10) ** (-max_scale)
                scaled = [d.quantize(quant) if d is not None else None for d in decs]
                return pa.array(scaled, type=pa.decimal128(precision, max_scale))
        return pa.array([float(v) if v is not None else None for v in vals], type=pa.float64())

    if all(isinstance(v, (Decimal, int, float)) and not isinstance(v, bool) for v in non_null):
        return pa.array([float(v) if v is not None else None for v in vals], type=pa.float64())

    if all(isinstance(v, datetime) for v in non_null):
        has_tz = any(v.tzinfo is not None for v in non_null)
        if has_tz:
            norm_dt = [
                (v.astimezone(UTC) if v.tzinfo is not None else v.replace(tzinfo=UTC))
                if v is not None
                else None
                for v in vals
            ]
            return pa.array(norm_dt, type=pa.timestamp("us", tz="UTC"))
        return pa.array(vals, type=pa.timestamp("us"))

    if all(isinstance(v, date) and not isinstance(v, datetime) for v in non_null):
        return pa.array(vals, type=pa.date32())

    return pa.array([str(v) if v is not None else None for v in vals], type=pa.string())


def _rows_to_arrow_table(
    rows: Sequence[Mapping[str, Any]],
    columns: Sequence[ColumnDisplayMeta],
) -> pa.Table:
    col_keys: list[str] = [c.key for c in columns]
    if not col_keys and rows:
        col_keys = [str(k) for k in rows[0].keys()]
    elif rows:
        existing = set(col_keys)
        for k in rows[0].keys():
            ks = str(k)
            if ks not in existing:
                col_keys.append(ks)
                existing.add(ks)

    if not col_keys:
        return pa.table({})

    if not rows:
        return pa.table({key: pa.array([], type=pa.string()) for key in col_keys})

    arrays = {key: _build_arrow_column([row.get(key) for row in rows]) for key in col_keys}
    return pa.table(arrays)


@runtime_checkable
class ParquetStore(Protocol):
    """Pluggable storage backend for immutable per-session Zstd Parquet DataObjects."""

    def write_rows(
        self,
        session_id: str,
        obj_id: str,
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[ColumnDisplayMeta],
    ) -> str:
        """Atomically persist rows as an immutable Zstd Parquet file and return logical URI."""

    def read_table(self, session_id: str, obj_id: str) -> Any:
        """Read a validated session Parquet file into a PyArrow Table."""

    def read_rows(
        self,
        session_id: str,
        obj_id: str,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read rows from a validated session Parquet file into Python dicts."""

    def exists(self, session_id: str, obj_id: str) -> bool:
        """Return True if the validated Parquet object physically exists."""

    def delete(self, session_id: str, obj_id: str) -> bool:
        """Delete one Parquet file and prune its session directory if empty."""

    def delete_session(self, session_id: str) -> int:
        """Delete all Parquet files belonging to session_id and return removed file count."""

    def sweep_expired(
        self,
        *,
        ttl_hours: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove expired Parquet/tmp files and empty session directories."""


class LocalParquetStore:
    """Local filesystem Zstd Parquet store with atomic rename and path-traversal protection."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        ttl_hours: int = 24,
        lazy_sweep_interval_sec: float = 300.0,
    ) -> None:
        if ttl_hours < 1:
            raise ValueError("ttl_hours 必须 >= 1")
        self._base_dir = Path(base_dir)
        self._ttl_hours = ttl_hours
        self._lazy_sweep_interval_sec = lazy_sweep_interval_sec
        self._last_sweep_monotonic = 0.0

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    @property
    def ttl_hours(self) -> int:
        return self._ttl_hours

    def _resolve_session_dir(self, session_id: str) -> Path:
        sid = validate_session_id(session_id)
        root = self._base_dir.resolve()
        target = (root / sid).resolve()
        if not target.is_relative_to(root) or target == root:
            raise ValueError(f"非法的会话存储路径: {session_id!r}")
        return target

    def _resolve_parquet_path(self, session_id: str, obj_id: str) -> Path:
        sid, oid = validate_parquet_ids(session_id, obj_id)
        root = self._base_dir.resolve()
        target = (root / sid / f"{oid}.parquet").resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"非法的 Parquet 存储路径: {session_id!r}/{obj_id!r}")
        return target

    def write_rows(
        self,
        session_id: str,
        obj_id: str,
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[ColumnDisplayMeta],
    ) -> str:
        sid, oid = validate_parquet_ids(session_id, obj_id)
        self._maybe_lazy_sweep()

        final_path = self._resolve_parquet_path(sid, oid)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        table = _rows_to_arrow_table(rows, columns)

        tmp_path = final_path.parent / f".{oid}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            pq.write_table(table, tmp_path, compression="zstd")
            os.replace(tmp_path, final_path)
        except BaseException:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        return f"{sid}/{oid}.parquet"

    def read_table(self, session_id: str, obj_id: str) -> pa.Table:
        path = self._resolve_parquet_path(session_id, obj_id)
        if not path.is_file():
            raise FileNotFoundError(f"Parquet 文件不存在: {session_id}/{obj_id}.parquet")
        return pq.read_table(path)

    def read_rows(
        self,
        session_id: str,
        obj_id: str,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        table = self.read_table(session_id, obj_id)
        if limit is not None and limit >= 0:
            table = table.slice(0, limit)
        rows: list[dict[str, Any]] = table.to_pylist()
        return rows

    def exists(self, session_id: str, obj_id: str) -> bool:
        path = self._resolve_parquet_path(session_id, obj_id)
        return path.is_file()

    def delete(self, session_id: str, obj_id: str) -> bool:
        path = self._resolve_parquet_path(session_id, obj_id)
        if not path.exists():
            return False
        path.unlink(missing_ok=True)
        self._prune_empty_dir(path.parent)
        return True

    def delete_session(self, session_id: str) -> int:
        sess_dir = self._resolve_session_dir(session_id)
        if not sess_dir.is_dir():
            return 0
        count = sum(1 for item in sess_dir.iterdir() if item.is_file())
        shutil.rmtree(sess_dir, ignore_errors=True)
        return count

    def sweep_expired(
        self,
        *,
        ttl_hours: int | None = None,
        now: datetime | None = None,
    ) -> int:
        effective_ttl = self._ttl_hours if ttl_hours is None else ttl_hours
        if effective_ttl < 1:
            raise ValueError("ttl_hours 必须 >= 1")
        if not self._base_dir.is_dir():
            self._last_sweep_monotonic = time.monotonic()
            return 0

        now_dt = now if now is not None else datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
        cutoff_ts = now_dt.timestamp() - (effective_ttl * 3600.0)

        removed = 0
        root = self._base_dir.resolve()
        for entry in list(root.iterdir()):
            if not entry.is_dir():
                continue
            for file_path in list(entry.iterdir()):
                if not file_path.is_file():
                    continue
                if file_path.suffix not in (".parquet", ".tmp"):
                    continue
                try:
                    if file_path.stat().st_mtime <= cutoff_ts:
                        file_path.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
            self._prune_empty_dir(entry)

        self._last_sweep_monotonic = time.monotonic()
        return removed

    def _maybe_lazy_sweep(self) -> None:
        now_mono = time.monotonic()
        if (
            self._last_sweep_monotonic > 0.0
            and (now_mono - self._last_sweep_monotonic) < self._lazy_sweep_interval_sec
        ):
            return
        try:
            self.sweep_expired()
        except OSError as exc:
            logger.warning("Lazy Parquet TTL sweep failed: %s", exc)

    def _prune_empty_dir(self, directory: Path) -> None:
        try:
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass


def invalidate_and_cleanup_objects(
    session_id: str,
    objects: Sequence[DataObjectMeta],
    *,
    parquet_store: ParquetStore,
    current_watermarks: Mapping[str, str | None],
    now_utc: datetime | None = None,
) -> tuple[list[DataObjectMeta], list[str], dict[str, str]]:
    """Directly invalidate expired/rolled/drifted DataObjects and delete their Parquet files."""
    now = now_utc if now_utc is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    updated: list[DataObjectMeta] = []
    newly_invalidated: list[str] = []
    reasons: dict[str, str] = {}

    for meta in objects:
        reason = check_object_invalidation_reason(
            meta,
            current_watermarks=current_watermarks,
            now_utc=now,
        )
        if reason is None:
            updated.append(meta)
            continue
        reasons[meta.obj_id] = reason
        if meta.invalidated_at is None:
            try:
                parquet_store.delete(session_id, meta.obj_id)
            except ValueError:
                pass
            updated.append(replace(meta, invalidated_at=now))
            newly_invalidated.append(meta.obj_id)
        else:
            updated.append(meta)

    return updated, newly_invalidated, reasons
