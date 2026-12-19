"""Immutable Zstd Parquet storage with path-traversal protection and TTL cleanup."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import pyarrow as pa
import pyarrow.parquet as pq

from datapilot.core.contracts import Additivity, ColumnMeta, DataObjectMeta, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError

_OBJ_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")


def _infer_logical_type(
    arrow_type: pa.DataType, declared_additivity: Additivity
) -> LogicalDataType:
    if pa.types.is_boolean(arrow_type):
        return LogicalDataType.BOOLEAN
    if (
        pa.types.is_integer(arrow_type)
        or pa.types.is_floating(arrow_type)
        or pa.types.is_decimal(arrow_type)
    ):
        return LogicalDataType.NUMERIC
    if pa.types.is_temporal(arrow_type):
        return LogicalDataType.TEMPORAL
    if pa.types.is_null(arrow_type) and declared_additivity is not Additivity.NONE:
        return LogicalDataType.NUMERIC
    return LogicalDataType.DIMENSION


def _build_arrow_column(values: list[Any], declared_additivity: Additivity) -> pa.Array:
    if not values or all(value is None for value in values):
        arrow_type = pa.float64() if declared_additivity is not Additivity.NONE else pa.string()
        return pa.array(values, type=arrow_type)
    try:
        return pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        non_null = [value for value in values if value is not None]
        if all(
            isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
            for value in non_null
        ):
            return pa.array(
                [None if value is None else float(value) for value in values], type=pa.float64()
            )
        return pa.array(
            [None if value is None else str(value) for value in values], type=pa.string()
        )


def _normalize_additivity_maps(
    column_additivity: Mapping[str, Additivity] | None,
) -> tuple[Mapping[str, Additivity], dict[str, Additivity]]:
    if not column_additivity:
        return {}, {}
    return column_additivity, {key.lower(): val for key, val in column_additivity.items()}


def _lookup_additivity(
    name: str, exact: Mapping[str, Additivity], lower: Mapping[str, Additivity]
) -> Additivity:
    if name in exact:
        return exact[name]
    return lower.get(name.lower(), Additivity.NONE)


def _build_columns_meta(
    schema: pa.Schema, column_additivity: Mapping[str, Additivity] | None
) -> tuple[ColumnMeta, ...]:
    if len(schema) == 0:
        raise RecoverableToolError("EMPTY_COLUMNS", "Result set must contain at least one column.")
    if len(set(schema.names)) != len(schema.names):
        raise RecoverableToolError("DUPLICATE_COLUMNS", "Duplicate column names in result set.")
    exact_map, lower_map = _normalize_additivity_maps(column_additivity)
    columns_meta: list[ColumnMeta] = []
    for field in schema:
        declared = _lookup_additivity(field.name, exact_map, lower_map)
        logical_type = _infer_logical_type(field.type, declared)
        effective = declared if logical_type is LogicalDataType.NUMERIC else Additivity.NONE
        columns_meta.append(
            ColumnMeta(name=field.name, data_type=logical_type, additivity=effective)
        )
    return tuple(columns_meta)


class ParquetStore:
    """Manages immutable Zstd-compressed Parquet data objects within a confined root directory."""

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir.resolve()
        self._base_dir.mkdir(parents=True, exist_ok=True)

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def _validate_obj_id(self, obj_id: str) -> str:
        if not _OBJ_ID_RE.match(obj_id):
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED",
                f"Invalid object identifier {obj_id!r}; must match {_OBJ_ID_RE.pattern}.",
            )
        return obj_id

    def _object_path(self, obj_id: str) -> Path:
        safe_id = self._validate_obj_id(obj_id)
        raw_target = self._base_dir / f"{safe_id}.parquet"
        if raw_target.is_symlink():
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED", f"Symlink object target blocked: {obj_id!r}"
            )
        candidate = raw_target.resolve(strict=False)
        if not candidate.is_relative_to(self._base_dir) or candidate.parent != self._base_dir:
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED", f"Object path escapes storage root: {obj_id!r}"
            )
        return candidate

    def _resolve_safe_uri(self, parquet_uri: str) -> Path:
        raw = parquet_uri.strip()
        if not raw or "\x00" in raw:
            raise FailClosedError("PATH_TRAVERSAL_BLOCKED", "Empty or invalid parquet URI.")
        if "://" in raw:
            if not raw.lower().startswith("file://"):
                raise FailClosedError(
                    "PATH_TRAVERSAL_BLOCKED", f"Unsupported URI scheme in {parquet_uri!r}."
                )
            parsed = urlparse(raw)
            if parsed.netloc not in ("", "localhost"):
                raise FailClosedError(
                    "PATH_TRAVERSAL_BLOCKED", f"Remote file URI blocked: {parquet_uri!r}"
                )
            path_obj = Path(url2pathname(unquote(parsed.path)))
        else:
            path_obj = Path(raw)
        if ".." in path_obj.parts or (path_obj.drive and not path_obj.is_absolute()):
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED", f"Parent directory traversal blocked: {parquet_uri!r}"
            )
        candidate = path_obj if path_obj.is_absolute() else (self._base_dir / path_obj)
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED", f"Unable to resolve parquet path: {parquet_uri!r}"
            ) from exc
        if (
            not resolved.is_relative_to(self._base_dir)
            or resolved == self._base_dir
            or resolved.suffix.lower() != ".parquet"
        ):
            raise FailClosedError(
                "PATH_TRAVERSAL_BLOCKED", f"Parquet URI escapes storage root: {parquet_uri!r}"
            )
        return resolved

    def write_arrow_table(
        self,
        obj_id: str,
        table: pa.Table,
        *,
        source_kind: Literal["warehouse", "duckdb", "sandbox", "upload"],
        upstream_ids: tuple[str, ...] = (),
        filter_signature: str = "",
        column_additivity: Mapping[str, Additivity] | None = None,
    ) -> DataObjectMeta:
        target = self._object_path(obj_id)
        if target.exists():
            raise FailClosedError(
                "IMMUTABLE_OBJECT_EXISTS", f"Immutable object '{obj_id}' already exists."
            )
        columns_meta = _build_columns_meta(table.schema, column_additivity)
        tmp_path = self._base_dir / f".{obj_id}.{uuid.uuid4().hex}.tmp"
        try:
            pq.write_table(table, tmp_path, compression="zstd")
            try:
                os.link(tmp_path, target)
            except FileExistsError as exc:
                raise FailClosedError(
                    "IMMUTABLE_OBJECT_EXISTS", f"Immutable object '{obj_id}' already exists."
                ) from exc
            except OSError:
                if target.exists():
                    raise FailClosedError(
                        "IMMUTABLE_OBJECT_EXISTS", f"Immutable object '{obj_id}' already exists."
                    ) from None
                try:
                    os.rename(tmp_path, target)
                except FileExistsError as exc:
                    raise FailClosedError(
                        "IMMUTABLE_OBJECT_EXISTS", f"Immutable object '{obj_id}' already exists."
                    ) from exc
        finally:
            tmp_path.unlink(missing_ok=True)
        return DataObjectMeta(
            obj_id=obj_id,
            source_kind=source_kind,
            upstream_ids=tuple(upstream_ids),
            filter_signature=filter_signature,
            parquet_uri=str(target),
            columns=columns_meta,
            row_count=table.num_rows,
            created_at=datetime.now(UTC),
        )

    def write_rows(
        self,
        obj_id: str,
        columns: Sequence[str],
        rows: Sequence[Mapping[str, Any]],
        *,
        source_kind: Literal["warehouse", "duckdb", "sandbox", "upload"],
        upstream_ids: tuple[str, ...] = (),
        filter_signature: str = "",
        column_additivity: Mapping[str, Additivity] | None = None,
    ) -> DataObjectMeta:
        if not columns:
            raise RecoverableToolError(
                "EMPTY_COLUMNS", "Result set must contain at least one column."
            )
        if len(set(columns)) != len(columns):
            raise RecoverableToolError("DUPLICATE_COLUMNS", "Duplicate column names in result set.")
        exact_map, lower_map = _normalize_additivity_maps(column_additivity)
        arrays = [
            _build_arrow_column(
                [row.get(col) for row in rows],
                _lookup_additivity(col, exact_map, lower_map),
            )
            for col in columns
        ]
        table = pa.Table.from_arrays(arrays, names=list(columns))
        return self.write_arrow_table(
            obj_id,
            table,
            source_kind=source_kind,
            upstream_ids=upstream_ids,
            filter_signature=filter_signature,
            column_additivity=column_additivity,
        )

    def read_arrow_table(self, meta: DataObjectMeta) -> pa.Table:
        self._validate_obj_id(meta.obj_id)
        path = self._resolve_safe_uri(meta.parquet_uri)
        if not path.is_file():
            raise FailClosedError(
                "PARQUET_OBJECT_NOT_FOUND",
                f"Parquet object '{meta.obj_id}' not found in storage.",
            )
        return pq.read_table(path)

    def read_rows(self, meta: DataObjectMeta, *, limit: int | None = None) -> list[dict[str, Any]]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative.")
        table = self.read_arrow_table(meta)
        if limit is not None:
            table = table.slice(0, limit)
        rows: list[dict[str, Any]] = table.to_pylist()
        return rows

    def cleanup_expired(self, ttl_hours: float, *, now: datetime | None = None) -> int:
        if ttl_hours < 0:
            raise ValueError("ttl_hours must be non-negative.")
        ref_time = now if now is not None else datetime.now(UTC)
        if ref_time.tzinfo is None:
            ref_time = ref_time.replace(tzinfo=UTC)
        cutoff = ref_time.timestamp() - ttl_hours * 3600.0
        removed = 0
        for path in self._base_dir.glob("*.parquet"):
            if path.is_symlink():
                continue
            resolved = path.resolve(strict=False)
            if not resolved.is_relative_to(self._base_dir):
                continue
            if resolved.stat().st_mtime <= cutoff:
                resolved.unlink(missing_ok=True)
                removed += 1
        return removed
