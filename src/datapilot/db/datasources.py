"""Encrypted datasource repository backed by SQLAlchemy 2.0 Core and CredentialCipher."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher
from datapilot.data.adapters.base import WarehouseConnectionConfig
from datapilot.db.tables import datasources as datasources_table

type DatasourceDialect = Literal["doris", "mysql"]


def _strip_required(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


class DatasourceCreate(BaseModel):
    """Input contract for creating or updating a warehouse datasource with encrypted storage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    dialect: DatasourceDialect
    host: str
    port: int = Field(ge=1, le=65535)
    username: str
    password: SecretStr = Field(default=SecretStr(""), repr=False)
    database: str
    id: str | None = None
    connect_timeout_sec: int = Field(default=10, ge=1)
    query_timeout_sec: int = Field(default=30, ge=1)
    exec_mem_limit_bytes: int = Field(default=2_147_483_648, ge=1)
    workload_group: str | None = None
    max_partitions: int = Field(default=90, ge=1)
    max_full_scan_rows: int = Field(default=500_000, ge=1)
    forbidden_catalogs: frozenset[str] = frozenset({"mysql_catalog"})
    extra_options: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True

    @field_validator("dialect", mode="before")
    @classmethod
    def _normalize_dialect(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("name", "host", "username", "database")
    @classmethod
    def _validate_non_empty(cls, value: str, info: Any) -> str:
        return _strip_required(value, str(info.field_name))

    @field_validator("id")
    @classmethod
    def _validate_optional_id(cls, value: str | None) -> str | None:
        return _strip_required(value, "id") if value is not None else None

    @field_serializer("password")
    def _redact_password(self, _value: SecretStr) -> str:
        return "***"

    def __repr__(self) -> str:
        return (
            f"DatasourceCreate(name={self.name!r}, dialect={self.dialect!r}, "
            f"host={self.host!r}, port={self.port}, database={self.database!r}, password='***')"
        )

    __str__ = __repr__


class DatasourceRecord(BaseModel):
    """Persisted datasource metadata; never stores or exposes plaintext credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    dialect: DatasourceDialect
    host: str
    port: int = Field(ge=1, le=65535)
    username: str
    encrypted_password: str = Field(min_length=1, repr=False)
    database: str
    connect_timeout_sec: int = Field(default=10, ge=1)
    query_timeout_sec: int = Field(default=30, ge=1)
    exec_mem_limit_bytes: int = Field(default=2_147_483_648, ge=1)
    workload_group: str | None = None
    max_partitions: int = Field(default=90, ge=1)
    max_full_scan_rows: int = Field(default=500_000, ge=1)
    forbidden_catalogs: frozenset[str] = frozenset({"mysql_catalog"})
    extra_options: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("dialect", mode="before")
    @classmethod
    def _normalize_dialect(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("id", "name", "host", "username", "database", "encrypted_password")
    @classmethod
    def _validate_non_empty(cls, value: str, info: Any) -> str:
        return _strip_required(value, str(info.field_name))

    @field_serializer("encrypted_password")
    def _redact_encrypted_password(self, _value: str) -> str:
        return "***"

    def to_connection_config(self) -> WarehouseConnectionConfig:
        """Convert this record into an immutable Layer 2 WarehouseConnectionConfig."""
        return WarehouseConnectionConfig(
            host=self.host,
            port=self.port,
            user=self.username,
            encrypted_password=self.encrypted_password,
            database=self.database,
            connect_timeout_sec=self.connect_timeout_sec,
            query_timeout_sec=self.query_timeout_sec,
            exec_mem_limit_bytes=self.exec_mem_limit_bytes,
            workload_group=self.workload_group,
            max_partitions=self.max_partitions,
            max_full_scan_rows=self.max_full_scan_rows,
            forbidden_catalogs=self.forbidden_catalogs,
        )

    def __repr__(self) -> str:
        return (
            f"DatasourceRecord(id={self.id!r}, name={self.name!r}, dialect={self.dialect!r}, "
            f"host={self.host!r}, port={self.port}, database={self.database!r}, "
            f"encrypted_password='***')"
        )

    __str__ = __repr__


def _row_to_record(row: Mapping[Any, Any]) -> DatasourceRecord:
    return DatasourceRecord(
        id=str(row["id"]),
        name=str(row["name"]),
        dialect=row["dialect"],
        host=str(row["host"]),
        port=int(row["port"]),
        username=str(row["username"]),
        encrypted_password=str(row["encrypted_password"]),
        database=str(row["database"]),
        connect_timeout_sec=int(row["connect_timeout_sec"]),
        query_timeout_sec=int(row["query_timeout_sec"]),
        exec_mem_limit_bytes=int(row["exec_mem_limit_bytes"]),
        workload_group=row["workload_group"],
        max_partitions=int(row["max_partitions"]),
        max_full_scan_rows=int(row["max_full_scan_rows"]),
        forbidden_catalogs=frozenset(row["forbidden_catalogs"] or ()),
        extra_options=dict(row["extra_options"] or {}),
        is_active=bool(row["is_active"]),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


class DatasourceRepository:
    """Async SQLAlchemy Core repository managing encrypted warehouse datasources."""

    def __init__(self, engine: AsyncEngine, cipher: CredentialCipher) -> None:
        self._engine = engine
        self._cipher = cipher

    async def save(self, payload: DatasourceCreate) -> DatasourceRecord:
        """Encrypt credentials and upsert a datasource record keyed by unique name."""
        now = datetime.now(UTC)
        encrypted_password = self._cipher.encrypt(payload.password.get_secret_value())
        datasource_id = payload.id or str(uuid.uuid4())
        # Validate connection config constraints before persisting.
        WarehouseConnectionConfig(
            host=payload.host,
            port=payload.port,
            user=payload.username,
            encrypted_password=encrypted_password,
            database=payload.database,
            connect_timeout_sec=payload.connect_timeout_sec,
            query_timeout_sec=payload.query_timeout_sec,
            exec_mem_limit_bytes=payload.exec_mem_limit_bytes,
            workload_group=payload.workload_group,
            max_partitions=payload.max_partitions,
            max_full_scan_rows=payload.max_full_scan_rows,
            forbidden_catalogs=payload.forbidden_catalogs,
        )
        values: dict[str, Any] = {
            "id": datasource_id,
            "name": payload.name,
            "dialect": payload.dialect,
            "host": payload.host,
            "port": payload.port,
            "username": payload.username,
            "encrypted_password": encrypted_password,
            "database": payload.database,
            "connect_timeout_sec": payload.connect_timeout_sec,
            "query_timeout_sec": payload.query_timeout_sec,
            "exec_mem_limit_bytes": payload.exec_mem_limit_bytes,
            "workload_group": payload.workload_group,
            "max_partitions": payload.max_partitions,
            "max_full_scan_rows": payload.max_full_scan_rows,
            "forbidden_catalogs": sorted(payload.forbidden_catalogs),
            "extra_options": dict(payload.extra_options),
            "is_active": payload.is_active,
            "created_at": now,
            "updated_at": now,
        }
        update_values = {k: v for k, v in values.items() if k not in {"id", "name", "created_at"}}
        stmt = (
            pg_insert(datasources_table)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[datasources_table.c.name],
                set_=update_values,
            )
            .returning(datasources_table)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
            row = result.mappings().one()
        return _row_to_record(row)

    async def get_by_id(self, datasource_id: str) -> DatasourceRecord | None:
        stmt = select(datasources_table).where(datasources_table.c.id == datasource_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_record(row) if row is not None else None

    async def get_by_name(self, name: str) -> DatasourceRecord | None:
        stmt = select(datasources_table).where(datasources_table.c.name == name)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_record(row) if row is not None else None

    async def list_all(self, *, active_only: bool = True) -> list[DatasourceRecord]:
        stmt = select(datasources_table).order_by(datasources_table.c.name.asc())
        if active_only:
            stmt = stmt.where(datasources_table.c.is_active.is_(True))
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_record(row) for row in rows]

    async def get_connection_config(self, datasource_id: str) -> WarehouseConnectionConfig:
        """Load an active datasource and verify credential decryption (Fail-Closed)."""
        record = await self.get_by_id(datasource_id)
        if record is None or not record.is_active:
            raise FailClosedError(
                "DATASOURCE_NOT_FOUND",
                f"Active datasource '{datasource_id}' does not exist.",
            )
        # Fail-closed check ensuring this repository's cipher can decrypt the stored token.
        decrypted = ""
        try:
            decrypted = self._cipher.decrypt(record.encrypted_password)
        finally:
            decrypted = ""
        del decrypted
        return record.to_connection_config()

    async def update_by_id(
        self,
        datasource_id: str,
        payload: DatasourceCreate,
        *,
        preserve_password: bool = False,
    ) -> DatasourceRecord | None:
        """Update an existing datasource by ID, optionally preserving its encrypted password."""
        now = datetime.now(UTC)
        try:
            async with self._engine.begin() as conn:
                existing_row = (
                    (
                        await conn.execute(
                            select(datasources_table)
                            .where(datasources_table.c.id == datasource_id)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing_row is None:
                    return None
                existing = _row_to_record(existing_row)
                encrypted_password = (
                    existing.encrypted_password
                    if preserve_password
                    else self._cipher.encrypt(payload.password.get_secret_value())
                )
                WarehouseConnectionConfig(
                    host=payload.host,
                    port=payload.port,
                    user=payload.username,
                    encrypted_password=encrypted_password,
                    database=payload.database,
                    connect_timeout_sec=payload.connect_timeout_sec,
                    query_timeout_sec=payload.query_timeout_sec,
                    exec_mem_limit_bytes=payload.exec_mem_limit_bytes,
                    workload_group=payload.workload_group,
                    max_partitions=payload.max_partitions,
                    max_full_scan_rows=payload.max_full_scan_rows,
                    forbidden_catalogs=payload.forbidden_catalogs,
                )
                stmt = (
                    update(datasources_table)
                    .where(datasources_table.c.id == datasource_id)
                    .values(
                        name=payload.name,
                        dialect=payload.dialect,
                        host=payload.host,
                        port=payload.port,
                        username=payload.username,
                        encrypted_password=encrypted_password,
                        database=payload.database,
                        connect_timeout_sec=payload.connect_timeout_sec,
                        query_timeout_sec=payload.query_timeout_sec,
                        exec_mem_limit_bytes=payload.exec_mem_limit_bytes,
                        workload_group=payload.workload_group,
                        max_partitions=payload.max_partitions,
                        max_full_scan_rows=payload.max_full_scan_rows,
                        forbidden_catalogs=sorted(payload.forbidden_catalogs),
                        extra_options=dict(payload.extra_options),
                        is_active=payload.is_active,
                        updated_at=now,
                    )
                    .returning(datasources_table)
                )
                row = (await conn.execute(stmt)).mappings().one_or_none()
        except IntegrityError as exc:
            raise FailClosedError(
                "DATASOURCE_NAME_EXISTS",
                f"Datasource name '{payload.name}' already exists.",
            ) from exc
        return _row_to_record(row) if row is not None else None

    async def delete(self, datasource_id: str) -> bool:
        stmt = delete(datasources_table).where(datasources_table.c.id == datasource_id)
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return (result.rowcount or 0) > 0
