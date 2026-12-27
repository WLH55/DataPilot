"""Standalone PostgreSQL repository for warehouse datasources, table sync, and watermarks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import RowMapping, and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.errors import DataPilotError, NotFoundError
from datapilot.core.security import PasswordCipher
from datapilot.data.adapters import (
    DatasourceConnectionConfig,
    DatasourceOptions,
    KeyModel,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
    WarehouseEngine,
    create_warehouse_adapter,
    validate_sql_identifier,
    validate_table_filter,
)
from datapilot.db.tables import (
    semantic_active_releases,
    semantic_assets,
    semantic_domain_releases,
    semantic_drift_issues,
    warehouse_datasources,
    warehouse_table_states,
)
from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    CodeStr,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    MetricAsset,
    NonEmptyStr,
    SingleMetricAsset,
    TableAsset,
    TablePartStr,
    compute_asset_key,
    extract_scope_columns,
)
from datapilot.semantic.linter import parse_safe_query
from datapilot.semantic.probes import (
    DriftedAssetImpact,
    DuplicateKeySample,
    JoinProbeResult,
    MetricSmokeItem,
    PhysicalColumnDrift,
    SmokePreviewReport,
    analyze_extra_condition,
    build_duplicate_key_samples_sql,
    build_key_uniqueness_sql,
    build_left_join_fanout_sql,
    build_metric_route_smoke_sql,
    build_partitioned_key_uniqueness_sql,
    detect_missing_release_columns,
    detect_table_drifts,
    evaluate_left_join_fanout_probe,
    evaluate_uniqueness_join_probe,
    extract_baseline_type_from_detail,
    find_drifted_release_assets,
    is_schema_drift_db_error,
    is_type_change_breaking,
    select_changed_metrics,
    select_changed_routes,
    split_table_ref_parts,
)
from datapilot.semantic.release import parse_release_package
from datapilot.semantic.store import (
    StoredDriftIssue,
    _impact_identity,
    _load_all_active_releases_in_tx,
    _require_actor,
    _row_to_drift_issue,
    _row_to_stored_asset,
    _upsert_drift_impacts_in_tx,
)
from datapilot.semantic.sync import (
    SyncPlan,
    TableStateSnapshot,
    WatermarkProbeResult,
    build_suggested_grain,
    compute_schema_fingerprint,
    format_watermark_value,
    plan_table_sync,
)

__all__ = [
    "DatasourceInput",
    "DriftPatrolReport",
    "JoinProbeResult",
    "MetricSmokeItem",
    "SmokePreviewReport",
    "StoredDatasource",
    "StoredDriftIssue",
    "SyncPlan",
    "TableStateSnapshot",
    "WarehouseSyncStore",
    "WatermarkProbeResult",
]


class DatasourceInput(BaseModel):
    """Validated write payload for registering or updating a read-only datasource."""

    model_config = ConfigDict(extra="forbid")

    code: CodeStr
    name: NonEmptyStr
    engine: WarehouseEngine
    host: NonEmptyStr
    port: int = Field(ge=1, le=65535)
    database_name: TablePartStr
    username: NonEmptyStr
    password: str = Field(default="", repr=False)
    options: DatasourceOptions = Field(default_factory=DatasourceOptions)

    @field_validator("database_name")
    @classmethod
    def _validate_database_name(cls, value: str) -> str:
        return validate_sql_identifier(value, "database_name")


@dataclass(frozen=True, slots=True)
class StoredDatasource:
    """Read-only datasource metadata (never exposes plaintext or ciphertext password)."""

    code: str
    name: str
    engine: WarehouseEngine
    host: str
    port: int
    database_name: str
    username: str
    options: DatasourceOptions
    status: AssetStatus
    updated_by: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DriftPatrolReport:
    """Summary returned by schema drift patrol or single-table error recheck."""

    checked_tables: int
    changed_tables: tuple[str, ...] = ()
    missing_tables: tuple[str, ...] = ()
    opened_issues: tuple[StoredDriftIssue, ...] = ()
    resolved_count: int = 0


def _row_to_stored_datasource(row: RowMapping) -> StoredDatasource:
    raw_engine = row["engine"]
    if raw_engine not in ("doris", "mysql"):
        raise ValueError(f"invalid warehouse_datasources.engine: {raw_engine!r}")
    raw_status = row["status"]
    if raw_status not in ("active", "disabled"):
        raise ValueError(f"invalid warehouse_datasources.status: {raw_status!r}")
    return StoredDatasource(
        code=str(row["code"]),
        name=str(row["name"]),
        engine=cast(WarehouseEngine, raw_engine),
        host=str(row["host"]),
        port=int(row["port"]),
        database_name=str(row["database_name"]),
        username=str(row["username"]),
        options=DatasourceOptions.model_validate(row["options"] or {}),
        status=cast(AssetStatus, raw_status),
        updated_by=str(row["updated_by"]),
        updated_at=row["updated_at"],
    )


def _row_to_table_state(row: RowMapping) -> TableStateSnapshot:
    raw_cols = row["columns_snapshot"] or []
    columns = tuple(PhysicalColumnInfo.from_dict(item) for item in raw_cols)
    raw_key_model = row["key_model"]
    key_model: KeyModel | None = (
        cast(KeyModel, raw_key_model) if raw_key_model is not None else None
    )
    return TableStateSnapshot(
        table_ref=str(row["table_ref"]),
        schema_fingerprint=str(row["schema_fingerprint"]),
        columns_snapshot=columns,
        key_model=key_model,
        suggested_grain=row["suggested_grain"],
        watermark_date=row["watermark_date"],
        schema_synced_at=row["schema_synced_at"],
        watermark_checked_at=row["watermark_checked_at"],
    )


def _split_physical_fqn(table_fqn: str) -> tuple[str, str]:
    parts = table_fqn.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"物理表 table_fqn 必须为 'database.table' 二段式: {table_fqn!r}")
    return parts[0], parts[1]


def _columns_signature(
    columns: Sequence[PhysicalColumnInfo],
) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (
            col.column_name.casefold(),
            col.data_type.strip().casefold(),
            (col.raw_type or col.data_type).strip().casefold(),
        )
        for col in columns
    )


class WarehouseSyncStore:
    """Asynchronous repository for encrypted datasources, table sync, and watermark probing."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        cipher: PasswordCipher | None = None,
        adapter_factory: Callable[[DatasourceConnectionConfig], WarehouseAdapter] | None = None,
    ) -> None:
        self._engine = engine
        self._cipher = cipher
        self._adapter_factory: Callable[[DatasourceConnectionConfig], WarehouseAdapter] = (
            adapter_factory or create_warehouse_adapter
        )

    def _require_cipher(self) -> PasswordCipher:
        return self._cipher if self._cipher is not None else PasswordCipher.from_env()

    async def upsert_datasource(
        self,
        payload: Mapping[str, Any] | DatasourceInput,
        *,
        actor: str,
        keep_existing_password: bool = False,
    ) -> StoredDatasource:
        """Validate, encrypt password, and upsert a datasource without resurrecting disabled."""
        cleaned_actor = _require_actor(actor)
        ds = (
            payload
            if isinstance(payload, DatasourceInput)
            else DatasourceInput.model_validate(payload)
        )
        encrypted_pw = self._require_cipher().encrypt(ds.password)
        options_json = ds.options.model_dump(mode="json")
        update_fields: dict[str, Any] = {
            "name": ds.name,
            "engine": ds.engine,
            "host": ds.host,
            "port": ds.port,
            "database_name": ds.database_name,
            "username": ds.username,
            "options": options_json,
            "updated_by": cleaned_actor,
            "updated_at": func.now(),
        }
        if not keep_existing_password:
            update_fields["encrypted_password"] = encrypted_pw

        stmt = (
            pg_insert(warehouse_datasources)
            .values(
                code=ds.code,
                name=ds.name,
                engine=ds.engine,
                host=ds.host,
                port=ds.port,
                database_name=ds.database_name,
                username=ds.username,
                encrypted_password=encrypted_pw,
                options=options_json,
                status="active",
                updated_by=cleaned_actor,
                updated_at=func.now(),
            )
            .on_conflict_do_update(
                index_elements=["code"],
                set_=update_fields,
            )
            .returning(warehouse_datasources)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_stored_datasource(row)

    async def get_datasource(
        self,
        code: str,
        *,
        include_disabled: bool = True,
    ) -> StoredDatasource | None:
        """Fetch non-sensitive datasource metadata by code."""
        conditions = [warehouse_datasources.c.code == code]
        if not include_disabled:
            conditions.append(warehouse_datasources.c.status == "active")
        stmt = select(warehouse_datasources).where(and_(*conditions))
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_stored_datasource(row)

    async def list_datasources(
        self,
        *,
        include_disabled: bool = False,
    ) -> list[StoredDatasource]:
        """List registered datasources ordered by code without exposing passwords."""
        stmt = select(warehouse_datasources)
        if not include_disabled:
            stmt = stmt.where(warehouse_datasources.c.status == "active")
        stmt = stmt.order_by(warehouse_datasources.c.code)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_stored_datasource(row) for row in rows]

    async def _set_datasource_status(
        self,
        code: str,
        *,
        status: AssetStatus,
        actor: str,
    ) -> StoredDatasource:
        cleaned_actor = _require_actor(actor)
        stmt = (
            update(warehouse_datasources)
            .where(warehouse_datasources.c.code == code)
            .values(status=status, updated_by=cleaned_actor, updated_at=func.now())
            .returning(warehouse_datasources)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"datasource not found: {code}")
        return _row_to_stored_datasource(row)

    async def disable_datasource(self, code: str, *, actor: str) -> StoredDatasource:
        """Mark an existing datasource disabled; idempotent if already disabled."""
        return await self._set_datasource_status(code, status="disabled", actor=actor)

    async def enable_datasource(self, code: str, *, actor: str) -> StoredDatasource:
        """Mark an existing datasource active; idempotent if already active."""
        return await self._set_datasource_status(code, status="active", actor=actor)

    async def _build_adapter(self, datasource_code: str) -> tuple[WarehouseAdapter, str]:
        stmt = select(warehouse_datasources).where(warehouse_datasources.c.code == datasource_code)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"datasource not found: {datasource_code}")
        if row["status"] != "active":
            raise DataPilotError(f"数据源已停用，无法连接: {datasource_code}")
        plaintext_pw = self._require_cipher().decrypt(str(row["encrypted_password"]))
        cfg = DatasourceConnectionConfig(
            engine=cast(WarehouseEngine, row["engine"]),
            host=str(row["host"]),
            port=int(row["port"]),
            database_name=str(row["database_name"]),
            username=str(row["username"]),
            password=plaintext_pw,
            options=DatasourceOptions.model_validate(row["options"] or {}),
        )
        return self._adapter_factory(cfg), cfg.database_name

    async def open_adapter(self, datasource_code: str) -> tuple[WarehouseAdapter, str]:
        """Instantiate an active read-only WarehouseAdapter for datasource_code."""
        return await self._build_adapter(datasource_code)

    async def get_table_state(self, table_ref: str) -> TableStateSnapshot | None:
        """Read machine-probed table state for a table_ref, or None."""
        stmt = select(warehouse_table_states).where(warehouse_table_states.c.table_ref == table_ref)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_table_state(row)

    async def list_table_states(
        self,
        *,
        table_refs: Sequence[str] | None = None,
    ) -> list[TableStateSnapshot]:
        """List persisted machine table states ordered by table_ref."""
        stmt = select(warehouse_table_states)
        if table_refs is not None:
            if not table_refs:
                return []
            stmt = stmt.where(warehouse_table_states.c.table_ref.in_(table_refs))
        stmt = stmt.order_by(warehouse_table_states.c.table_ref)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_table_state(row) for row in rows]

    async def _load_sync_context(
        self,
        conn: AsyncConnection,
        table_refs: Sequence[str],
    ) -> tuple[
        dict[str, TableStateSnapshot],
        dict[str, tuple[TableAsset, AssetStatus]],
        dict[str, dict[str, tuple[ColumnAsset, AssetStatus]]],
    ]:
        if not table_refs:
            return {}, {}, {}
        state_rows = (
            (
                await conn.execute(
                    select(warehouse_table_states).where(
                        warehouse_table_states.c.table_ref.in_(table_refs)
                    )
                )
            )
            .mappings()
            .all()
        )
        existing_states = {str(row["table_ref"]): _row_to_table_state(row) for row in state_rows}

        asset_rows = (
            (
                await conn.execute(
                    select(semantic_assets).where(
                        semantic_assets.c.asset_type.in_(
                            [AssetType.TABLE.value, AssetType.COLUMN.value]
                        ),
                        semantic_assets.c.table_ref.in_(table_refs),
                    )
                )
            )
            .mappings()
            .all()
        )
        existing_tables: dict[str, tuple[TableAsset, AssetStatus]] = {}
        existing_columns: dict[str, dict[str, tuple[ColumnAsset, AssetStatus]]] = {}
        for row in asset_rows:
            stored = _row_to_stored_asset(row)
            if isinstance(stored.asset, TableAsset):
                existing_tables[stored.asset.table_ref] = (stored.asset, stored.status)
            elif isinstance(stored.asset, ColumnAsset):
                col_map = existing_columns.setdefault(stored.asset.table_ref, {})
                col_map[stored.asset.column_name.casefold()] = (stored.asset, stored.status)
        return existing_states, existing_tables, existing_columns

    async def sync_tables(
        self,
        datasource_code: str,
        *,
        database: str | None = None,
        tables: Sequence[str] | None = None,
        prefixes: Sequence[str] | None = None,
        all_tables: bool = False,
        actor: str | None = None,
        dry_run: bool = False,
    ) -> SyncPlan:
        """Preview or atomically commit warehouse table/column sync with human/machine isolation."""
        validate_table_filter(tables=tables, prefixes=prefixes, all_tables=all_tables)
        cleaned_actor: str | None = None if dry_run else _require_actor(actor or "")
        adapter, default_db = await self._build_adapter(datasource_code)
        target_db = default_db if database is None else database

        physical_tables = await adapter.inspect_tables(
            database=target_db,
            tables=tables,
            prefixes=prefixes,
            all_tables=all_tables,
        )
        if not physical_tables:
            return SyncPlan(datasource_code=datasource_code, database_name=target_db, tables=())

        table_refs = [
            f"{datasource_code}:{tbl.database_name}.{tbl.table_name}" for tbl in physical_tables
        ]
        if dry_run:
            async with self._engine.connect() as conn:
                states, ex_tables, ex_cols = await self._load_sync_context(conn, table_refs)
            return plan_table_sync(
                datasource_code=datasource_code,
                database_name=target_db,
                physical_tables=physical_tables,
                existing_states=states,
                existing_tables=ex_tables,
                existing_columns=ex_cols,
            )

        assert cleaned_actor is not None
        async with self._engine.begin() as conn:
            states, ex_tables, ex_cols = await self._load_sync_context(conn, table_refs)
            plan = plan_table_sync(
                datasource_code=datasource_code,
                database_name=target_db,
                physical_tables=physical_tables,
                existing_states=states,
                existing_tables=ex_tables,
                existing_columns=ex_cols,
            )

            for diff in plan.tables:
                snap = diff.state_snapshot
                cols_json = [col.to_dict() for col in snap.columns_snapshot]
                await conn.execute(
                    pg_insert(warehouse_table_states)
                    .values(
                        table_ref=snap.table_ref,
                        schema_fingerprint=snap.schema_fingerprint,
                        columns_snapshot=cols_json,
                        key_model=snap.key_model,
                        suggested_grain=snap.suggested_grain,
                        watermark_date=snap.watermark_date,
                        schema_synced_at=func.now(),
                        watermark_checked_at=snap.watermark_checked_at,
                    )
                    .on_conflict_do_update(
                        index_elements=["table_ref"],
                        set_={
                            "schema_fingerprint": snap.schema_fingerprint,
                            "columns_snapshot": cols_json,
                            "key_model": snap.key_model,
                            "suggested_grain": snap.suggested_grain,
                            "schema_synced_at": func.now(),
                        },
                    )
                )

                if diff.draft_table is not None:
                    d_code, t_ref = extract_scope_columns(diff.draft_table)
                    await conn.execute(
                        pg_insert(semantic_assets).values(
                            asset_type=AssetType.TABLE.value,
                            asset_key=compute_asset_key(diff.draft_table),
                            domain_code=d_code,
                            table_ref=t_ref,
                            content=diff.draft_table.model_dump(mode="json"),
                            status="active",
                            updated_by=cleaned_actor,
                            updated_at=func.now(),
                        )
                    )

                for col_asset in diff.draft_columns:
                    d_code, t_ref = extract_scope_columns(col_asset)
                    await conn.execute(
                        pg_insert(semantic_assets).values(
                            asset_type=AssetType.COLUMN.value,
                            asset_key=compute_asset_key(col_asset),
                            domain_code=d_code,
                            table_ref=t_ref,
                            content=col_asset.model_dump(mode="json"),
                            status="active",
                            updated_by=cleaned_actor,
                            updated_at=func.now(),
                        )
                    )

                if diff.columns_to_disable:
                    await conn.execute(
                        update(semantic_assets)
                        .where(
                            semantic_assets.c.asset_type == AssetType.COLUMN.value,
                            semantic_assets.c.asset_key.in_(diff.columns_to_disable),
                        )
                        .values(
                            status="disabled",
                            updated_by=cleaned_actor,
                            updated_at=func.now(),
                        )
                    )

            # Link manual sync commits with live release schema drift updates.
            drift_updates: dict[
                str, tuple[tuple[PhysicalColumnInfo, ...], PhysicalTableSchema | None]
            ] = {}
            schema_by_ref = {
                f"{datasource_code}:{tbl.database_name}.{tbl.table_name}": tbl
                for tbl in physical_tables
            }
            for diff in plan.tables:
                prev_state = states.get(diff.table_ref)
                prev_cols = prev_state.columns_snapshot if prev_state is not None else ()
                live_schema = schema_by_ref[diff.table_ref]
                raw_sig_changed = (
                    prev_state is None
                    or prev_state.schema_fingerprint in ("missing", "uninitialized")
                    or _columns_signature(live_schema.columns) != _columns_signature(prev_cols)
                )
                if (
                    raw_sig_changed
                    or diff.fingerprint_changed
                    or diff.dropped_physical_columns
                    or diff.type_changed_columns
                    or diff.added_physical_columns
                ):
                    drift_updates[diff.table_ref] = (prev_cols, live_schema)
            if drift_updates:
                await self._apply_table_drift_updates_in_tx(
                    conn, drift_updates, update_states=False
                )

        return plan

    async def refresh_watermarks(
        self,
        *,
        domain_code: str | None = None,
        table_refs: Sequence[str] | None = None,
    ) -> list[WatermarkProbeResult]:
        """Probe MAX(partition_column) and update ONLY warehouse_table_states."""
        if domain_code is None and not table_refs:
            raise ValueError("刷新水位线必须指定 domain_code 或 table_refs")

        requested_refs: list[str] = []
        seen_refs: set[str] = set()
        async with self._engine.connect() as conn:
            if domain_code is not None:
                dom_row = (
                    (
                        await conn.execute(
                            select(semantic_assets).where(
                                semantic_assets.c.asset_type == AssetType.DOMAIN.value,
                                semantic_assets.c.asset_key == domain_code,
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if dom_row is None:
                    raise NotFoundError(f"domain not found: {domain_code}")
                dom_stored = _row_to_stored_asset(dom_row)
                assert isinstance(dom_stored.asset, DomainAsset)
                for ref in dom_stored.asset.table_refs:
                    if ref not in seen_refs:
                        seen_refs.add(ref)
                        requested_refs.append(ref)

            explicit_refs: list[str] = []
            for ref in table_refs or ():
                if ref not in seen_refs:
                    seen_refs.add(ref)
                    requested_refs.append(ref)
                explicit_refs.append(ref)

            if not requested_refs:
                return []

            table_rows = (
                (
                    await conn.execute(
                        select(semantic_assets).where(
                            semantic_assets.c.asset_type == AssetType.TABLE.value,
                            semantic_assets.c.table_ref.in_(requested_refs),
                            semantic_assets.c.status == "active",
                        )
                    )
                )
                .mappings()
                .all()
            )
            active_tables: dict[str, TableAsset] = {}
            for row in table_rows:
                stored = _row_to_stored_asset(row)
                assert isinstance(stored.asset, TableAsset)
                active_tables[stored.asset.table_ref] = stored.asset

        for ref in explicit_refs:
            if ref not in active_tables:
                raise NotFoundError(f"active table not found: {ref}")

        adapter_cache: dict[str, WarehouseAdapter] = {}
        results: list[WatermarkProbeResult] = []
        updates: list[tuple[str, str | None]] = []

        for ref in requested_refs:
            table = active_tables.get(ref)
            if table is None:
                continue
            if not table.partition_column:
                results.append(
                    WatermarkProbeResult(
                        table_ref=ref,
                        partition_column=None,
                        watermark_date=None,
                        skipped=True,
                    )
                )
                continue

            adapter = adapter_cache.get(table.datasource)
            if adapter is None:
                adapter, _ = await self._build_adapter(table.datasource)
                adapter_cache[table.datasource] = adapter

            if table.view_sql is not None:
                parse_safe_query(table.view_sql)
                raw_max = await adapter.probe_max_value(
                    partition_column=table.partition_column,
                    view_sql=table.view_sql,
                )
            else:
                db_name, tbl_name = _split_physical_fqn(table.table_fqn)
                raw_max = await adapter.probe_max_value(
                    partition_column=table.partition_column,
                    database=db_name,
                    table_name=tbl_name,
                )

            wm_date = format_watermark_value(raw_max)
            results.append(
                WatermarkProbeResult(
                    table_ref=ref,
                    partition_column=table.partition_column,
                    watermark_date=wm_date,
                    skipped=False,
                )
            )
            updates.append((ref, wm_date))

        if updates:
            async with self._engine.begin() as conn:
                for ref, wm_date in updates:
                    await conn.execute(
                        pg_insert(warehouse_table_states)
                        .values(
                            table_ref=ref,
                            schema_fingerprint="uninitialized",
                            columns_snapshot=[],
                            watermark_date=wm_date,
                            schema_synced_at=func.now(),
                            watermark_checked_at=func.now(),
                        )
                        .on_conflict_do_update(
                            index_elements=["table_ref"],
                            set_={
                                "watermark_date": wm_date,
                                "watermark_checked_at": func.now(),
                            },
                        )
                    )

        return results

    async def _resolve_partition_date(
        self,
        table: TableAsset,
        adapter: WarehouseAdapter,
        cached_states: Mapping[str, TableStateSnapshot],
    ) -> str | None:
        if not table.partition_column:
            return None
        state = cached_states.get(table.table_ref)
        if state is not None and state.watermark_date:
            return state.watermark_date
        if table.view_sql is not None:
            parse_safe_query(table.view_sql)
            _, view_db, _ = split_table_ref_parts(table.table_ref)
            raw_max = await adapter.probe_max_value(
                partition_column=table.partition_column,
                database=view_db,
                view_sql=table.view_sql,
            )
        else:
            db_name, tbl_name = _split_physical_fqn(table.table_fqn)
            raw_max = await adapter.probe_max_value(
                partition_column=table.partition_column,
                database=db_name,
                table_name=tbl_name,
            )
        return format_watermark_value(raw_max)

    @staticmethod
    def _row_int(row: Mapping[str, Any], key: str) -> int:
        val = row.get(key)
        if val is None:
            for existing_key, existing_val in row.items():
                if str(existing_key).casefold() == key.casefold():
                    val = existing_val
                    break
        return 0 if val is None else int(val)

    @staticmethod
    def _row_field(row: Mapping[str, Any], key: str) -> Any:
        if key in row:
            return row[key]
        key_cf = key.casefold()
        for existing_key, existing_val in row.items():
            if str(existing_key).casefold() == key_cf:
                return existing_val
        return None

    async def probe_join(self, join_key: str) -> JoinProbeResult:
        """Probe live JOIN key uniqueness or 1-day LEFT JOIN row amplification."""
        async with self._engine.connect() as conn:
            join_row = (
                (
                    await conn.execute(
                        select(semantic_assets).where(
                            semantic_assets.c.asset_type == AssetType.JOIN.value,
                            semantic_assets.c.asset_key == join_key,
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if join_row is None:
                raise NotFoundError(f"join not found: {join_key}")
            stored_join = _row_to_stored_asset(join_row)
            assert isinstance(stored_join.asset, JoinAsset)
            join = stored_join.asset

            table_rows = (
                (
                    await conn.execute(
                        select(semantic_assets).where(
                            semantic_assets.c.asset_type == AssetType.TABLE.value,
                            semantic_assets.c.table_ref.in_(
                                [join.left_table_ref, join.right_table_ref]
                            ),
                        )
                    )
                )
                .mappings()
                .all()
            )
            tables_by_ref: dict[str, TableAsset] = {}
            for row in table_rows:
                stored_tbl = _row_to_stored_asset(row)
                assert isinstance(stored_tbl.asset, TableAsset)
                tables_by_ref[stored_tbl.asset.table_ref] = stored_tbl.asset

            state_rows = (
                (
                    await conn.execute(
                        select(warehouse_table_states).where(
                            warehouse_table_states.c.table_ref == join.left_table_ref
                        )
                    )
                )
                .mappings()
                .all()
            )
            states = {str(row["table_ref"]): _row_to_table_state(row) for row in state_rows}

        left_table = tables_by_ref.get(join.left_table_ref)
        if left_table is None:
            raise NotFoundError(f"table not found: {join.left_table_ref}")
        right_table = tables_by_ref.get(join.right_table_ref)
        if right_table is None:
            raise NotFoundError(f"table not found: {join.right_table_ref}")

        right_adapter, _ = await self._build_adapter(right_table.datasource)
        right_dialect = right_adapter.engine_type

        extra_analysis = (
            analyze_extra_condition(
                join.extra_condition,
                left_table_ref=join.left_table_ref,
                right_table_ref=join.right_table_ref,
                dialect=right_dialect,
            )
            if join.extra_condition
            else None
        )
        same_datasource = left_table.datasource == right_table.datasource

        if extra_analysis is not None and extra_analysis.is_cross_table and same_datasource:
            part_date = await self._resolve_partition_date(left_table, right_adapter, states)
            _, left_db, _ = split_table_ref_parts(left_table.table_ref)
            left_sql, left_params, joined_sql, joined_params = build_left_join_fanout_sql(
                left_table=left_table,
                right_table=right_table,
                join=join,
                dialect=right_dialect,
                partition_date=part_date,
            )
            left_rows_res = await right_adapter.fetch_rows(
                left_sql, params=left_params or None, max_rows=1, database=left_db
            )
            joined_rows_res = await right_adapter.fetch_rows(
                joined_sql, params=joined_params or None, max_rows=1, database=left_db
            )
            left_cnt = self._row_int(left_rows_res[0], "left_rows") if left_rows_res else 0
            joined_cnt = self._row_int(joined_rows_res[0], "joined_rows") if joined_rows_res else 0

            left_key_unique: bool | None = None
            if join.cardinality == "one_to_one":
                left_cols = [c.left_column for c in join.on]
                left_uniq_sql, left_uniq_params = build_partitioned_key_uniqueness_sql(
                    left_table, left_cols, dialect=right_dialect, partition_date=part_date
                )
                lu_res = await right_adapter.fetch_rows(
                    left_uniq_sql,
                    params=left_uniq_params or None,
                    max_rows=1,
                    database=left_db,
                )
                if lu_res:
                    lt = self._row_int(lu_res[0], "total_rows")
                    ln = self._row_int(lu_res[0], "null_key_rows")
                    ld = self._row_int(lu_res[0], "distinct_keys")
                    left_key_unique = max(0, lt - ln) == ld

            return evaluate_left_join_fanout_probe(
                join=join,
                left_rows=left_cnt,
                joined_rows=joined_cnt,
                partition_date=part_date,
                left_key_unique=left_key_unique,
            )

        cross_source_fallback = bool(
            extra_analysis is not None and extra_analysis.is_cross_table and not same_datasource
        )
        right_extra = (
            extra_analysis.right_only_sql
            if (extra_analysis is not None and not extra_analysis.is_cross_table)
            else None
        )
        right_cols = [c.right_column for c in join.on]
        _, right_db, _ = split_table_ref_parts(right_table.table_ref)
        right_uniq_sql = build_key_uniqueness_sql(
            right_table, right_cols, dialect=right_dialect, extra_where=right_extra
        )
        ru_rows = await right_adapter.fetch_rows(right_uniq_sql, max_rows=1, database=right_db)
        r_total = self._row_int(ru_rows[0], "total_rows") if ru_rows else 0
        r_null = self._row_int(ru_rows[0], "null_key_rows") if ru_rows else 0
        r_distinct = self._row_int(ru_rows[0], "distinct_keys") if ru_rows else 0

        samples: list[DuplicateKeySample] = []
        if max(0, r_total - r_null) > r_distinct:
            dup_sql = build_duplicate_key_samples_sql(
                right_table,
                right_cols,
                dialect=right_dialect,
                extra_where=right_extra,
                limit=5,
            )
            dup_rows = await right_adapter.fetch_rows(dup_sql, max_rows=5, database=right_db)
            for dup_row in dup_rows:
                samples.append(
                    DuplicateKeySample(
                        key_values={col: self._row_field(dup_row, col) for col in right_cols},
                        duplicate_count=self._row_int(dup_row, "dup_cnt"),
                    )
                )

        l_total: int | None = None
        l_null: int | None = None
        l_distinct: int | None = None
        if join.cardinality == "one_to_one":
            left_adapter = (
                right_adapter
                if same_datasource
                else (await self._build_adapter(left_table.datasource))[0]
            )
            _, left_db, _ = split_table_ref_parts(left_table.table_ref)
            left_cols = [c.left_column for c in join.on]
            left_uniq_sql = build_key_uniqueness_sql(
                left_table, left_cols, dialect=left_adapter.engine_type
            )
            lu_rows = await left_adapter.fetch_rows(left_uniq_sql, max_rows=1, database=left_db)
            l_total = self._row_int(lu_rows[0], "total_rows") if lu_rows else 0
            l_null = self._row_int(lu_rows[0], "null_key_rows") if lu_rows else 0
            l_distinct = self._row_int(lu_rows[0], "distinct_keys") if lu_rows else 0

        return evaluate_uniqueness_join_probe(
            join=join,
            right_total_rows=r_total,
            right_null_key_rows=r_null,
            right_distinct_keys=r_distinct,
            duplicate_samples=samples,
            left_total_rows=l_total,
            left_null_key_rows=l_null,
            left_distinct_keys=l_distinct,
            cross_source_fallback=cross_source_fallback,
        )

    async def smoke_preview_domain(self, domain_code: str) -> SmokePreviewReport:
        """Run 1-day partition smoke preview for newly added or modified metrics in a domain."""
        async with self._engine.connect() as conn:
            dom_row = (
                (
                    await conn.execute(
                        select(semantic_assets).where(
                            semantic_assets.c.asset_type == AssetType.DOMAIN.value,
                            semantic_assets.c.asset_key == domain_code,
                            semantic_assets.c.status == "active",
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if dom_row is None:
                raise NotFoundError(f"active domain not found: {domain_code}")
            dom_asset = _row_to_stored_asset(dom_row).asset
            assert isinstance(dom_asset, DomainAsset)

            metric_rows = (
                (
                    await conn.execute(
                        select(semantic_assets).where(
                            semantic_assets.c.asset_type == AssetType.METRIC.value,
                            semantic_assets.c.domain_code == domain_code,
                            semantic_assets.c.status == "active",
                        )
                    )
                )
                .mappings()
                .all()
            )
            edit_metrics: list[MetricAsset] = []
            for row in metric_rows:
                stored_m = _row_to_stored_asset(row)
                assert isinstance(stored_m.asset, (SingleMetricAsset, CompositeMetricAsset))
                edit_metrics.append(stored_m.asset)

            table_refs_needed = set(dom_asset.table_refs)
            for metric in edit_metrics:
                if isinstance(metric, SingleMetricAsset):
                    for route in metric.routes:
                        table_refs_needed.add(route.table_ref)

            active_tables: dict[str, TableAsset] = {}
            cached_states: dict[str, TableStateSnapshot] = {}
            if table_refs_needed:
                tbl_rows = (
                    (
                        await conn.execute(
                            select(semantic_assets).where(
                                semantic_assets.c.asset_type == AssetType.TABLE.value,
                                semantic_assets.c.table_ref.in_(table_refs_needed),
                                semantic_assets.c.status == "active",
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                for row in tbl_rows:
                    stored_t = _row_to_stored_asset(row)
                    assert isinstance(stored_t.asset, TableAsset)
                    active_tables[stored_t.asset.table_ref] = stored_t.asset

                st_rows = (
                    (
                        await conn.execute(
                            select(warehouse_table_states).where(
                                warehouse_table_states.c.table_ref.in_(table_refs_needed)
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                cached_states = {str(r["table_ref"]): _row_to_table_state(r) for r in st_rows}

            rel_row = (
                (
                    await conn.execute(
                        select(semantic_domain_releases)
                        .join(
                            semantic_active_releases,
                            and_(
                                semantic_active_releases.c.domain_code
                                == semantic_domain_releases.c.domain_code,
                                semantic_active_releases.c.release_id
                                == semantic_domain_releases.c.id,
                            ),
                        )
                        .where(semantic_active_releases.c.domain_code == domain_code)
                    )
                )
                .mappings()
                .one_or_none()
            )

        active_version: int | None = None
        active_metrics: list[MetricAsset] | None = None
        active_by_code: dict[str, MetricAsset] = {}
        if rel_row is not None:
            active_version = int(rel_row["version"])
            active_pkg = parse_release_package(rel_row["package"])
            active_metrics = list(active_pkg.metrics)
            active_by_code = {m.code: m for m in active_metrics}

        changed_metrics, skipped_unchanged = select_changed_metrics(edit_metrics, active_metrics)
        adapter_cache: dict[str, WarehouseAdapter] = {}
        partition_cache: dict[str, str | None] = {}
        items: list[MetricSmokeItem] = []

        for metric, change_type in changed_metrics:
            if isinstance(metric, CompositeMetricAsset):
                items.append(
                    MetricSmokeItem(
                        metric_code=metric.code,
                        metric_name=metric.name,
                        metric_kind="composite",
                        change_type=change_type,
                        status="skipped",
                        unit=metric.unit,
                        message="跨表/复合指标不直接发单库试算，请人工核验 reference_sql",
                    )
                )
                continue

            routes_to_probe = select_changed_routes(metric, active_by_code.get(metric.code))
            if not routes_to_probe:
                items.append(
                    MetricSmokeItem(
                        metric_code=metric.code,
                        metric_name=metric.name,
                        metric_kind="single",
                        change_type=change_type,
                        status="skipped",
                        unit=metric.unit,
                        message="仅删减已有路由，无新增或修改计算路由需要试算",
                    )
                )
                continue

            for route in routes_to_probe:
                try:
                    table = active_tables.get(route.table_ref)
                    if table is None:
                        raise ValueError(f"表资产未找到或已停用: {route.table_ref}")
                    adapter = adapter_cache.get(table.datasource)
                    if adapter is None:
                        adapter, _ = await self._build_adapter(table.datasource)
                        adapter_cache[table.datasource] = adapter

                    if table.table_ref not in partition_cache:
                        partition_cache[table.table_ref] = await self._resolve_partition_date(
                            table, adapter, cached_states
                        )
                    part_date = partition_cache[table.table_ref]

                    if table.partition_column and part_date is None:
                        items.append(
                            MetricSmokeItem(
                                metric_code=metric.code,
                                metric_name=metric.name,
                                metric_kind="single",
                                change_type=change_type,
                                status="ok",
                                table_ref=route.table_ref,
                                partition_date=None,
                                value=None,
                                unit=metric.unit,
                                row_count=0,
                                message="分区表暂无数据（空表）",
                            )
                        )
                        continue

                    smoke_sql, smoke_params = build_metric_route_smoke_sql(
                        table,
                        route,
                        dialect=adapter.engine_type,
                        partition_date=part_date,
                    )
                    _, tbl_db, _ = split_table_ref_parts(table.table_ref)
                    rows = await adapter.fetch_rows(
                        smoke_sql,
                        params=smoke_params or None,
                        max_rows=1,
                        database=tbl_db,
                    )
                    val = self._row_field(rows[0], "metric_value") if rows else None
                    cnt = self._row_int(rows[0], "row_count") if rows else 0
                    items.append(
                        MetricSmokeItem(
                            metric_code=metric.code,
                            metric_name=metric.name,
                            metric_kind="single",
                            change_type=change_type,
                            status="ok",
                            table_ref=route.table_ref,
                            partition_date=part_date,
                            value=val,
                            unit=metric.unit,
                            row_count=cnt,
                            message="冒烟试算完成",
                        )
                    )
                except Exception as exc:
                    items.append(
                        MetricSmokeItem(
                            metric_code=metric.code,
                            metric_name=metric.name,
                            metric_kind="single",
                            change_type=change_type,
                            status="error",
                            table_ref=route.table_ref,
                            unit=metric.unit,
                            message=f"试算失败: {exc}",
                        )
                    )

        return SmokePreviewReport(
            domain_code=domain_code,
            compared_against_version=active_version,
            items=tuple(items),
            skipped_unchanged_count=skipped_unchanged,
        )

    async def _apply_table_drift_updates_in_tx(
        self,
        conn: AsyncConnection,
        table_updates: Mapping[
            str, tuple[tuple[PhysicalColumnInfo, ...], PhysicalTableSchema | None]
        ],
        *,
        update_states: bool,
    ) -> tuple[list[StoredDriftIssue], int]:
        if not table_updates:
            return [], 0

        updated_refs = list(table_updates.keys())
        if update_states:
            for table_ref, (_prev_cols, live_schema) in table_updates.items():
                if live_schema is None:
                    await conn.execute(
                        pg_insert(warehouse_table_states)
                        .values(
                            table_ref=table_ref,
                            schema_fingerprint="missing",
                            columns_snapshot=[],
                            schema_synced_at=func.now(),
                        )
                        .on_conflict_do_update(
                            index_elements=["table_ref"],
                            set_={
                                "schema_fingerprint": "missing",
                                "columns_snapshot": [],
                                "schema_synced_at": func.now(),
                            },
                        )
                    )
                else:
                    fp = compute_schema_fingerprint(live_schema.columns)
                    grain = build_suggested_grain(live_schema.key_model, live_schema.key_columns)
                    cols_json = [c.to_dict() for c in live_schema.columns]
                    await conn.execute(
                        pg_insert(warehouse_table_states)
                        .values(
                            table_ref=table_ref,
                            schema_fingerprint=fp,
                            columns_snapshot=cols_json,
                            key_model=live_schema.key_model,
                            suggested_grain=grain,
                            schema_synced_at=func.now(),
                        )
                        .on_conflict_do_update(
                            index_elements=["table_ref"],
                            set_={
                                "schema_fingerprint": fp,
                                "columns_snapshot": cols_json,
                                "key_model": live_schema.key_model,
                                "suggested_grain": grain,
                                "schema_synced_at": func.now(),
                            },
                        )
                    )

        # Load currently active drift issues on updated tables to detect type-recovery baselines.
        existing_rows = (
            (
                await conn.execute(
                    select(semantic_drift_issues).where(
                        semantic_drift_issues.c.status == "incompatible",
                        semantic_drift_issues.c.table_ref.in_(updated_refs),
                    )
                )
            )
            .mappings()
            .all()
        )
        existing_issues = [_row_to_drift_issue(row) for row in existing_rows]

        active_type_baselines: dict[tuple[str, str], str] = {}
        for issue in existing_issues:
            if issue.drift_kind == "column_type_changed" and issue.column_name:
                orig_type = extract_baseline_type_from_detail(issue.detail)
                if orig_type:
                    active_type_baselines[(issue.table_ref, issue.column_name.casefold())] = (
                        orig_type
                    )

        drift_events: list[PhysicalColumnDrift] = []
        recovered_type_cols: set[tuple[str, str]] = set()
        updated_live_cols: dict[str, tuple[PhysicalColumnInfo, ...] | None] = {}

        for table_ref, (prev_cols, live_schema) in table_updates.items():
            if live_schema is None:
                updated_live_cols[table_ref] = None
                drift_events.append(
                    PhysicalColumnDrift(table_ref=table_ref, drift_kind="table_missing")
                )
                continue

            updated_live_cols[table_ref] = live_schema.columns
            live_by_cf = {c.column_name.casefold(): c for c in live_schema.columns}

            # Check if any previously type-drifted column recovered to a compatible baseline type.
            for (t_ref, col_cf), baseline_type in active_type_baselines.items():
                if t_ref != table_ref:
                    continue
                live_col = live_by_cf.get(col_cf)
                if live_col is not None:
                    live_type = live_col.raw_type or live_col.data_type
                    if not is_type_change_breaking(baseline_type, live_type):
                        recovered_type_cols.add((table_ref, col_cf))

            raw_events = detect_table_drifts(table_ref, prev_cols, live_schema.columns)
            for ev in raw_events:
                if ev.drift_kind == "column_type_changed" and ev.column_name and ev.new_type:
                    key = (table_ref, ev.column_name.casefold())
                    if key in recovered_type_cols:
                        continue
                    orig_baseline = active_type_baselines.get(key)
                    if orig_baseline is not None:
                        ev = PhysicalColumnDrift(
                            table_ref=ev.table_ref,
                            drift_kind="column_type_changed",
                            column_name=ev.column_name,
                            old_type=orig_baseline,
                            new_type=ev.new_type,
                        )
                drift_events.append(ev)

        active_releases = await _load_all_active_releases_in_tx(conn)
        impacts_map: dict[tuple[AssetType, str, str, str], DriftedAssetImpact] = {}
        missing_hit_ids: set[tuple[AssetType, str, str, str]] = set()

        for snap in active_releases:
            missing_ev = detect_missing_release_columns(snap.package, updated_live_cols)
            for imp in find_drifted_release_assets(snap.package, missing_ev):
                ident = _impact_identity(
                    imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name
                )
                missing_hit_ids.add(ident)
                impacts_map.setdefault(ident, imp)

            for imp in find_drifted_release_assets(snap.package, drift_events):
                ident = _impact_identity(
                    imp.asset_type, imp.asset_key, imp.table_ref, imp.column_name
                )
                impacts_map[ident] = imp

        persisted = await _upsert_drift_impacts_in_tx(conn, list(impacts_map.values()))

        resolve_ids: list[int] = []
        for issue in existing_issues:
            ident = _impact_identity(
                issue.asset_type, issue.asset_key, issue.table_ref, issue.column_name
            )
            if issue.drift_kind in ("table_missing", "column_dropped"):
                if ident not in missing_hit_ids:
                    resolve_ids.append(issue.id)
            elif issue.drift_kind == "column_type_changed" and issue.column_name:
                if (issue.table_ref, issue.column_name.casefold()) in recovered_type_cols:
                    resolve_ids.append(issue.id)

        if resolve_ids:
            await conn.execute(
                update(semantic_drift_issues)
                .where(semantic_drift_issues.c.id.in_(resolve_ids))
                .values(status="resolved", resolved_at=func.now())
            )
        return persisted, len(resolve_ids)

    async def patrol_schema_drift(
        self,
        *,
        datasource_code: str | None = None,
        table_refs: Sequence[str] | None = None,
    ) -> DriftPatrolReport:
        """Two-stage lightweight schema drift patrol via INFORMATION_SCHEMA.COLUMNS."""
        async with self._engine.connect() as conn:
            tracked_rows = (
                (
                    await conn.execute(
                        select(warehouse_table_states).where(
                            warehouse_table_states.c.schema_fingerprint != "uninitialized"
                        )
                    )
                )
                .mappings()
                .all()
            )
            states_by_ref = {
                str(row["table_ref"]): _row_to_table_state(row) for row in tracked_rows
            }

            active_releases = await _load_all_active_releases_in_tx(conn)
            release_phys_refs: set[str] = set()
            for snap in active_releases:
                for tbl in snap.package.tables:
                    if tbl.view_sql is None:
                        release_phys_refs.add(tbl.table_ref)

            active_ds_rows = (
                (
                    await conn.execute(
                        select(warehouse_datasources.c.code).where(
                            warehouse_datasources.c.status == "active"
                        )
                    )
                )
                .mappings()
                .all()
            )
            active_ds_codes = {str(r["code"]) for r in active_ds_rows}

        if table_refs is not None:
            candidates = list(dict.fromkeys(table_refs))
        else:
            candidates = sorted(set(states_by_ref) | release_phys_refs)

        target_refs: list[str] = []
        for ref in candidates:
            ds_code, db_name, _tbl_name = split_table_ref_parts(ref)
            if db_name is None:
                continue
            if datasource_code is not None and ds_code != datasource_code:
                continue
            if datasource_code is None and ds_code not in active_ds_codes:
                continue
            target_refs.append(ref)

        if not target_refs:
            return DriftPatrolReport(checked_tables=0)

        grouped: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for ref in target_refs:
            ds_code, db_name, tbl_name = split_table_ref_parts(ref)
            assert db_name is not None
            grouped.setdefault((ds_code, db_name), []).append((ref, tbl_name))

        adapter_cache: dict[str, WarehouseAdapter] = {}
        table_updates: dict[
            str, tuple[tuple[PhysicalColumnInfo, ...], PhysicalTableSchema | None]
        ] = {}
        changed_tables: list[str] = []
        missing_tables: list[str] = []

        for (ds_code, db_name), entries in grouped.items():
            adapter = adapter_cache.get(ds_code)
            if adapter is None:
                adapter, _ = await self._build_adapter(ds_code)
                adapter_cache[ds_code] = adapter

            tbl_names = [tbl_name for _, tbl_name in entries]
            raw_live_sigs = await adapter.fetch_table_column_signatures(
                database=db_name, table_names=tbl_names
            )
            live_sigs = {name.casefold(): sig for name, sig in raw_live_sigs.items()}
            needs_full_inspect: list[tuple[str, str]] = []

            for ref, tbl_name in entries:
                prev_state = states_by_ref.get(ref)
                live_sig = live_sigs.get(tbl_name.casefold())
                if live_sig is None:
                    missing_tables.append(ref)
                    prev_cols = prev_state.columns_snapshot if prev_state is not None else ()
                    table_updates[ref] = (prev_cols, None)
                    continue
                if prev_state is None or prev_state.schema_fingerprint == "missing":
                    needs_full_inspect.append((ref, tbl_name))
                    continue
                saved_sig = _columns_signature(prev_state.columns_snapshot)
                norm_live_sig = tuple(
                    (c_name.casefold(), d_type.casefold(), r_type.casefold())
                    for c_name, d_type, r_type in live_sig
                )
                if norm_live_sig != saved_sig:
                    needs_full_inspect.append((ref, tbl_name))

            if needs_full_inspect:
                full_schemas = await adapter.inspect_tables(
                    database=db_name,
                    tables=[tbl_name for _, tbl_name in needs_full_inspect],
                )
                by_name = {schema.table_name.casefold(): schema for schema in full_schemas}
                for ref, tbl_name in needs_full_inspect:
                    prev_state = states_by_ref.get(ref)
                    prev_cols = prev_state.columns_snapshot if prev_state is not None else ()
                    live_schema = by_name.get(tbl_name.casefold())
                    if live_schema is None:
                        missing_tables.append(ref)
                        table_updates[ref] = (prev_cols, None)
                        continue
                    if (
                        prev_state is None
                        or prev_state.schema_fingerprint == "missing"
                        or _columns_signature(live_schema.columns) != _columns_signature(prev_cols)
                    ):
                        changed_tables.append(ref)
                        table_updates[ref] = (prev_cols, live_schema)

        opened: list[StoredDriftIssue] = []
        resolved_count = 0
        if table_updates:
            async with self._engine.begin() as conn:
                opened, resolved_count = await self._apply_table_drift_updates_in_tx(
                    conn, table_updates, update_states=True
                )

        return DriftPatrolReport(
            checked_tables=len(target_refs),
            changed_tables=tuple(sorted(changed_tables)),
            missing_tables=tuple(sorted(missing_tables)),
            opened_issues=tuple(opened),
            resolved_count=resolved_count,
        )

    async def recheck_table_on_error(
        self,
        table_ref: str,
        *,
        error_code: int | None = None,
        error_message: str | None = None,
    ) -> DriftPatrolReport:
        """Immediately re-inspect one physical table upon a 1054/1146 warehouse error."""
        if not is_schema_drift_db_error(error_code=error_code, error_message=error_message):
            return DriftPatrolReport(checked_tables=0)

        ds_code, db_name, tbl_name = split_table_ref_parts(table_ref)
        if db_name is None:
            raise ValueError(f"物理表 table_ref 必须为 'datasource:db.table' 格式: {table_ref!r}")

        prev_state = await self.get_table_state(table_ref)
        prev_cols = prev_state.columns_snapshot if prev_state is not None else ()
        adapter, _ = await self._build_adapter(ds_code)
        schemas = await adapter.inspect_tables(database=db_name, tables=[tbl_name])
        live_schema = schemas[0] if schemas else None

        async with self._engine.begin() as conn:
            opened, resolved_count = await self._apply_table_drift_updates_in_tx(
                conn, {table_ref: (prev_cols, live_schema)}, update_states=True
            )

        schema_changed = live_schema is not None and (
            prev_state is None
            or prev_state.schema_fingerprint in ("missing", "uninitialized")
            or _columns_signature(live_schema.columns) != _columns_signature(prev_cols)
        )
        return DriftPatrolReport(
            checked_tables=1,
            changed_tables=(table_ref,) if schema_changed else (),
            missing_tables=(table_ref,) if live_schema is None else (),
            opened_issues=tuple(opened),
            resolved_count=resolved_count,
        )

    async def list_drift_issues(
        self,
        *,
        domain_code: str | None = None,
        include_resolved: bool = False,
    ) -> list[StoredDriftIssue]:
        """List drift issues, scoped strictly to one published module's assets when filtered."""
        async with self._engine.connect() as conn:
            stmt = select(semantic_drift_issues)
            if not include_resolved:
                stmt = stmt.where(semantic_drift_issues.c.status == "incompatible")

            if domain_code is not None:
                global_asset_pairs: set[tuple[str, str]] = set()
                rel_row = (
                    (
                        await conn.execute(
                            select(semantic_domain_releases)
                            .join(
                                semantic_active_releases,
                                and_(
                                    semantic_active_releases.c.domain_code
                                    == semantic_domain_releases.c.domain_code,
                                    semantic_active_releases.c.release_id
                                    == semantic_domain_releases.c.id,
                                ),
                            )
                            .where(semantic_active_releases.c.domain_code == domain_code)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if rel_row is not None:
                    pkg = parse_release_package(rel_row["package"])
                    for tbl in pkg.tables:
                        global_asset_pairs.add((AssetType.TABLE.value, tbl.table_ref))
                    for join in pkg.joins:
                        if join.scope is None:
                            global_asset_pairs.add((AssetType.JOIN.value, compute_asset_key(join)))
                    for anchor in pkg.value_anchors:
                        global_asset_pairs.add(
                            (AssetType.VALUE_ANCHOR.value, compute_asset_key(anchor))
                        )

                if global_asset_pairs:
                    stmt = stmt.where(
                        or_(
                            semantic_drift_issues.c.domain_code == domain_code,
                            and_(
                                semantic_drift_issues.c.domain_code.is_(None),
                                tuple_(
                                    semantic_drift_issues.c.asset_type,
                                    semantic_drift_issues.c.asset_key,
                                ).in_(sorted(global_asset_pairs)),
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(semantic_drift_issues.c.domain_code == domain_code)

            stmt = stmt.order_by(
                semantic_drift_issues.c.detected_at.desc(),
                semantic_drift_issues.c.id.desc(),
            )
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_drift_issue(row) for row in rows]
