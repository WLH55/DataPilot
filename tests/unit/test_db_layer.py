"""Offline L1 unit tests for src/datapilot/db/ (SQLAlchemy 2.0 Core + psycopg3)."""

from __future__ import annotations

import ast
import asyncio
import sys
import traceback
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.fernet import Fernet
from pgvector.sqlalchemy import HALFVEC
from pydantic import SecretStr, ValidationError
from sqlalchemy import BigInteger, DateTime, Integer, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import ArgumentError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher
from datapilot.db import (
    METADATA,
    DatabasePool,
    DatabaseSettings,
    DatasourceCreate,
    DatasourceRecord,
    DatasourceRepository,
    create_async_engine,
    create_sync_engine,
    ensure_compatible_event_loop_policy,
)

EXPECTED_TABLES = frozenset(
    {
        "datasources",
        "semantic_tables",
        "semantic_columns",
        "semantic_terms",
        "semantic_metrics",
        "semantic_rules",
        "semantic_events",
        "value_anchors",
        "semantic_fewshots",
        "semantic_embeddings",
        "data_objects",
        "user_preferences",
        "skills",
        "audit_traces",
        "sql_audit_logs",
        "users",
        "user_sessions",
        "roles",
        "role_table_grants",
        "user_roles",
        "user_rls_scopes",
        "chat_sessions",
        "chat_turns",
        "departments",
        "department_members",
        "department_invitations",
        "department_table_grants",
        "llm_model_configs",
    }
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
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        scalar_value: Any = None,
        rowcount: int = 0,
    ) -> None:
        self._rows = rows or []
        self._scalar_value = scalar_value
        self.rowcount = rowcount

    def mappings(self) -> _StubMappingsResult:
        return _StubMappingsResult(self._rows)

    def scalar(self) -> Any:
        return self._scalar_value


class _StubAsyncConnection:
    def __init__(self, engine: _StubAsyncEngine) -> None:
        self._engine = engine

    async def execute(self, stmt: Any, params: Mapping[str, Any] | None = None) -> _StubResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        bound = dict(compiled.params)
        if params:
            bound.update(params)
        self._engine.executed.append((str(compiled), bound))
        if self._engine.raise_on_execute is not None:
            raise self._engine.raise_on_execute
        return self._engine.next_results.pop(0)


class _StubAsyncEngine:
    """In-memory stub standing in for SQLAlchemy AsyncEngine in offline L1 tests."""

    def __init__(
        self,
        results: list[_StubResult] | None = None,
        *,
        raise_on_execute: BaseException | None = None,
    ) -> None:
        self.next_results: list[_StubResult] = list(results or [])
        self.raise_on_execute = raise_on_execute
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.disposed = False

    @asynccontextmanager
    async def connect(self) -> Any:
        yield _StubAsyncConnection(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield _StubAsyncConnection(self)

    async def dispose(self) -> None:
        self.disposed = True


def _sample_datasource_row(
    cipher: CredentialCipher,
    *,
    datasource_id: str = "ds-001",
    name: str = "warehouse_mysql",
    plaintext: str = "TopSecret#99",
    is_active: bool = True,
) -> dict[str, Any]:
    return {
        "id": datasource_id,
        "name": name,
        "dialect": "mysql",
        "host": "127.0.0.1",
        "port": 13306,
        "username": "ro_user",
        "encrypted_password": cipher.encrypt(plaintext),
        "database": "analytics",
        "connect_timeout_sec": 10,
        "query_timeout_sec": 30,
        "exec_mem_limit_bytes": 2_147_483_648,
        "workload_group": None,
        "max_partitions": 90,
        "max_full_scan_rows": 500_000,
        "forbidden_catalogs": ["mysql_catalog"],
        "extra_options": {},
        "is_active": is_active,
        "created_at": None,
        "updated_at": None,
    }


def test_metadata_defines_all_28_tables_and_types() -> None:
    assert len(EXPECTED_TABLES) == 28
    assert frozenset(METADATA.tables.keys()) == EXPECTED_TABLES
    for table_name, table in METADATA.tables.items():
        pk_cols = list(table.primary_key.columns)
        expected_pk_len = 2 if table_name in {"user_roles", "department_members"} else 1
        assert len(pk_cols) == expected_pk_len, (
            f"{table_name} must have {expected_pk_len} opaque Text PK column(s)"
        )
        assert all(isinstance(col.type, Text) for col in pk_cols), f"{table_name} PK must be Text"
        for col in table.columns:
            if isinstance(col.type, DateTime):
                assert col.type.timezone is True, f"{table_name}.{col.name} must be tz-aware"

    emb_table = METADATA.tables["semantic_embeddings"]
    emb_col = emb_table.c.embedding
    assert isinstance(emb_col.type, HALFVEC)
    assert emb_col.type.dim is None
    assert isinstance(emb_table.c.dimensions.type, Integer)

    ds_table = METADATA.tables["datasources"]
    assert isinstance(ds_table.c.exec_mem_limit_bytes.type, BigInteger)


def test_metadata_declares_required_trigram_gin_and_partial_unique_indexes() -> None:
    required_trgm: dict[str, set[str]] = {
        "semantic_tables": {"table_fqn", "description"},
        "semantic_terms": {"name", "description"},
        "semantic_metrics": {"name", "display_name", "description"},
        "value_anchors": {"normalized_value"},
    }
    for table_name, expected_cols in required_trgm.items():
        table = METADATA.tables[table_name]
        found_cols: set[str] = set()
        for idx in table.indexes:
            pg_using = idx.dialect_options["postgresql"].get("using")
            pg_ops = idx.dialect_options["postgresql"].get("ops") or {}
            if pg_using == "gin":
                for col_name, op_class in pg_ops.items():
                    if op_class == "gin_trgm_ops":
                        found_cols.add(col_name)
        assert expected_cols <= found_cols, f"Missing gin_trgm_ops on {table_name}: {found_cols}"

    pref_indexes = {str(idx.name): idx for idx in METADATA.tables["user_preferences"].indexes}
    active_uq = pref_indexes["uq_user_preferences_active_key"]
    assert active_uq.unique is True
    assert active_uq.dialect_options["postgresql"].get("where") is not None


def test_db_package_has_zero_orm_and_zero_asyncpg_imports() -> None:
    db_root = Path(__file__).resolve().parents[2] / "src" / "datapilot" / "db"
    py_files = list(db_root.rglob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("sqlalchemy.orm")
                    assert not alias.name.startswith("asyncpg")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("sqlalchemy.orm")
                assert not node.module.startswith("asyncpg")


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "postgresql+asyncpg://datapilot:SecretPass123@127.0.0.1:15432/datapilot",
        "postgresql://datapilot:SecretPass123@127.0.0.1:15432/datapilot",
        "sqlite:///tmp/local.db",
        "mysql+pymysql://root:SecretPass123@127.0.0.1:13306/db",
        "postgresql+psycopg://",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:badport/datapilot",
        "postgresql+psycopg://u:SecretPass123@[::1/datapilot",
        "postgresql+psycopg://u:SecretPass123@:15432/datapilot",
        "postgresql+psycopg://u:SecretPass123@127.0.0.1:15432/",
    ],
)
def test_database_settings_rejects_non_psycopg_urls_fail_closed(bad_url: str) -> None:
    with pytest.raises(FailClosedError) as exc_info:
        DatabaseSettings(database_url=bad_url)
    assert exc_info.value.code == "INVALID_DATABASE_URL"
    assert exc_info.value.__cause__ is None
    assert "SecretPass123" not in str(exc_info.value)
    formatted_tb = "".join(traceback.format_exception(exc_info.value))
    assert "SecretPass123" not in formatted_tb


def test_database_settings_hides_password_on_argument_error_and_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "TopPgSecret#42"
    url_with_secret = f"postgresql+psycopg://dp_user:{secret}@127.0.0.1:15432/dp_db"
    with pytest.raises(ValidationError) as val_exc:
        DatabaseSettings(database_url=url_with_secret, pool_size=0)
    assert secret not in str(val_exc.value)
    assert secret not in "".join(traceback.format_exception(val_exc.value))

    def _raise_arg_error(raw: str) -> Any:
        raise ArgumentError(f"Could not parse SQLAlchemy URL from string '{raw}'")

    monkeypatch.setattr("datapilot.db.config.make_url", _raise_arg_error)
    with pytest.raises(FailClosedError) as arg_exc:
        DatabaseSettings(database_url=url_with_secret)
    assert arg_exc.value.code == "INVALID_DATABASE_URL"
    assert arg_exc.value.__cause__ is None
    assert secret not in str(arg_exc.value)
    assert secret not in "".join(traceback.format_exception(arg_exc.value))


def test_database_settings_env_and_password_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATAPILOT_DATABASE_URL",
        "postgresql+psycopg://dp_user:VerySecret99@127.0.0.1:15432/dp_db",
    )
    monkeypatch.setenv("DATAPILOT_POOL_SIZE", "8")
    settings = DatabaseSettings()
    assert settings.pool_size == 8
    assert (
        settings.database_url == "postgresql+psycopg://dp_user:VerySecret99@127.0.0.1:15432/dp_db"
    )
    assert "VerySecret99" not in repr(settings)
    assert "VerySecret99" not in str(settings)
    assert "VerySecret99" not in settings.redacted_url()
    dumped = settings.model_dump()
    assert dumped["database_url"] == settings.redacted_url()
    assert "VerySecret99" not in str(dumped)
    assert "VerySecret99" not in settings.model_dump_json()
    sync_engine = create_sync_engine(settings)
    try:
        assert sync_engine.url.password == "VerySecret99"
    finally:
        sync_engine.dispose()


async def test_engine_helpers_and_database_pool_lifecycle() -> None:
    ensure_compatible_event_loop_policy()
    if sys.platform == "win32":
        assert isinstance(asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy)
        assert isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)

    settings = DatabaseSettings()
    sync_engine = create_sync_engine(settings)
    try:
        assert sync_engine.url.drivername == "postgresql+psycopg"
    finally:
        sync_engine.dispose()

    async_engine = create_async_engine(settings)
    try:
        assert async_engine.url.drivername == "postgresql+psycopg"
    finally:
        await async_engine.dispose()

    ok_stub = _StubAsyncEngine([_StubResult(scalar_value=1)])
    async with DatabasePool(settings, engine=cast(AsyncEngine, ok_stub)) as pool:
        assert await pool.ping() is True
        assert "datapilot_dev_local" not in repr(pool)
    assert ok_stub.disposed is True

    fail_stub = _StubAsyncEngine(
        raise_on_execute=OperationalError("SELECT 1", {}, Exception("connection refused"))
    )
    fail_pool = DatabasePool(settings, engine=cast(AsyncEngine, fail_stub))
    assert await fail_pool.ping() is False
    await fail_pool.dispose()
    assert fail_stub.disposed is True


async def test_datasource_repository_encrypts_and_redacts_credentials() -> None:
    cipher = CredentialCipher([Fernet.generate_key()])
    plaintext = "SuperSecretWarehouse!42"
    payload = DatasourceCreate(
        id="ds-mysql-1",
        name="prod_mysql",
        dialect="mysql",
        host="127.0.0.1",
        port=13306,
        username="ro_analyst",
        password=SecretStr(plaintext),
        database="analytics",
    )
    assert plaintext not in repr(payload)
    assert plaintext not in str(payload)
    assert plaintext not in str(payload.model_dump())

    returned_row = _sample_datasource_row(
        cipher,
        datasource_id="ds-mysql-1",
        name="prod_mysql",
        plaintext=plaintext,
    )
    stub = _StubAsyncEngine([_StubResult(rows=[returned_row])])
    repo = DatasourceRepository(cast(AsyncEngine, stub), cipher)

    saved = await repo.save(payload)
    assert isinstance(saved, DatasourceRecord)
    assert saved.id == "ds-mysql-1"
    assert plaintext not in repr(saved)
    assert plaintext not in str(saved)
    assert plaintext not in str(saved.model_dump())
    assert saved.model_dump()["encrypted_password"] == "***"
    assert saved.encrypted_password != plaintext
    assert cipher.decrypt(saved.encrypted_password) == plaintext

    # Confirm the SQL bound parameter sent to PostgreSQL was encrypted, never plaintext.
    assert len(stub.executed) == 1
    _sql_text, bound_params = stub.executed[0]
    stored_token = bound_params["encrypted_password"]
    assert stored_token != plaintext
    assert cipher.decrypt(stored_token) == plaintext


async def test_datasource_repository_empty_password_and_fail_closed_decryption() -> None:
    cipher_a = CredentialCipher([Fernet.generate_key()])
    cipher_b = CredentialCipher([Fernet.generate_key()])

    doris_payload = DatasourceCreate(
        id="ds-doris-1",
        name="local_doris",
        dialect="doris",
        host="127.0.0.1",
        port=19030,
        username="root",
        password=SecretStr(""),
        database="analytics",
    )
    doris_row = _sample_datasource_row(
        cipher_a,
        datasource_id="ds-doris-1",
        name="local_doris",
        plaintext="",
    )
    doris_row["dialect"] = "doris"
    doris_row["port"] = 19030
    doris_row["username"] = "root"

    stub = _StubAsyncEngine(
        [
            _StubResult(rows=[doris_row]),
            _StubResult(rows=[doris_row]),
            _StubResult(rows=[doris_row]),
            _StubResult(rows=[]),
            _StubResult(rows=[{**doris_row, "is_active": False}]),
        ]
    )
    repo_a = DatasourceRepository(cast(AsyncEngine, stub), cipher_a)
    repo_b = DatasourceRepository(cast(AsyncEngine, stub), cipher_b)

    saved = await repo_a.save(doris_payload)
    assert saved.encrypted_password != ""
    assert cipher_a.decrypt(saved.encrypted_password) == ""

    # Valid cipher verifies decryption and builds WarehouseConnectionConfig.
    conn_cfg = await repo_a.get_connection_config("ds-doris-1")
    assert conn_cfg.host == "127.0.0.1"
    assert conn_cfg.user == "root"
    assert conn_cfg.encrypted_password == saved.encrypted_password
    assert cipher_a.decrypt(conn_cfg.encrypted_password) == ""

    # Wrong cipher fails closed on get_connection_config.
    with pytest.raises(FailClosedError) as exc_bad_key:
        await repo_b.get_connection_config("ds-doris-1")
    assert exc_bad_key.value.code == "CREDENTIAL_DECRYPT_FAILED"

    # Missing or inactive datasource fails closed.
    with pytest.raises(FailClosedError) as exc_missing:
        await repo_a.get_connection_config("ds-does-not-exist")
    assert exc_missing.value.code == "DATASOURCE_NOT_FOUND"

    with pytest.raises(FailClosedError) as exc_inactive:
        await repo_a.get_connection_config("ds-doris-1")
    assert exc_inactive.value.code == "DATASOURCE_NOT_FOUND"


async def test_datasource_repository_read_list_delete_operations() -> None:
    cipher = CredentialCipher([Fernet.generate_key()])
    row = _sample_datasource_row(cipher, datasource_id="ds-9", name="bi_mysql")
    stub = _StubAsyncEngine(
        [
            _StubResult(rows=[row]),
            _StubResult(rows=[row]),
            _StubResult(rows=[row]),
            _StubResult(rowcount=1),
            _StubResult(rowcount=0),
        ]
    )
    repo = DatasourceRepository(cast(AsyncEngine, stub), cipher)

    assert (await repo.get_by_id("ds-9")) is not None
    by_name = await repo.get_by_name("bi_mysql")
    assert by_name is not None and by_name.id == "ds-9"
    listed = await repo.list_all(active_only=True)
    assert len(listed) == 1 and listed[0].name == "bi_mysql"
    assert await repo.delete("ds-9") is True
    assert await repo.delete("ds-9") is False
