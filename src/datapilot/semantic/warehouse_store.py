"""Standalone PostgreSQL repository for warehouse datasources, table sync, and watermarks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import RowMapping, and_, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.errors import DataPilotError, NotFoundError
from datapilot.core.security import PasswordCipher
from datapilot.data.adapters import (
    DatasourceConnectionConfig,
    DatasourceOptions,
    KeyModel,
    PhysicalColumnInfo,
    WarehouseAdapter,
    WarehouseEngine,
    create_warehouse_adapter,
    validate_sql_identifier,
    validate_table_filter,
)
from datapilot.db.tables import (
    semantic_assets,
    warehouse_datasources,
    warehouse_table_states,
)
from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    CodeStr,
    ColumnAsset,
    DomainAsset,
    NonEmptyStr,
    TableAsset,
    TablePartStr,
    compute_asset_key,
    extract_scope_columns,
)
from datapilot.semantic.linter import parse_safe_query
from datapilot.semantic.store import _require_actor, _row_to_stored_asset
from datapilot.semantic.sync import (
    SyncPlan,
    TableStateSnapshot,
    WatermarkProbeResult,
    format_watermark_value,
    plan_table_sync,
)

__all__ = [
    "DatasourceInput",
    "StoredDatasource",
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
                set_={
                    "name": ds.name,
                    "engine": ds.engine,
                    "host": ds.host,
                    "port": ds.port,
                    "database_name": ds.database_name,
                    "username": ds.username,
                    "encrypted_password": encrypted_pw,
                    "options": options_json,
                    "updated_by": cleaned_actor,
                    "updated_at": func.now(),
                },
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
