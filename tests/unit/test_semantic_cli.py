"""Tests for the thin semantic governance CLI."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key
from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    compute_asset_key,
)
from datapilot.semantic.cli import main
from datapilot.semantic.store import SemanticAssetStore


def test_cli_missing_db_url_and_actor_return_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATAPILOT_ENV_FILE", "none")
    monkeypatch.delenv("DATAPILOT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATAPILOT_ACTOR", raising=False)

    assert main(["lint", "--domain", "realtime"]) == 1
    assert "DATAPILOT_DATABASE_URL" in capsys.readouterr().err

    dummy = tmp_path / "empty.yaml"
    dummy.write_text("", encoding="utf-8")
    assert (
        main(["--database-url", "postgresql://postgres@127.0.0.1:5432/x", "import", str(dummy)])
        == 1
    )
    assert "DATAPILOT_ACTOR" in capsys.readouterr().err


async def test_cli_loads_layered_dotenv_defaults(
    pg_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_url = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "")
    assert db_url
    (tmp_path / ".env").write_text(
        f"DATAPILOT_DATABASE_URL={db_url}\nDATAPILOT_ACTOR=dotenv_base\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.dev").write_text("DATAPILOT_ACTOR=dotenv_dev\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATAPILOT_ENV_FILE", raising=False)
    monkeypatch.setenv("DATAPILOT_ENV", "dev")
    monkeypatch.delenv("DATAPILOT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATAPILOT_ACTOR", raising=False)

    seed = tmp_path / "domain.yaml"
    seed.write_text("domains:\n  - code: env_demo\n    name: 环境变量示例\n", encoding="utf-8")
    rc = await asyncio.to_thread(main, ["import", str(seed)])
    assert rc == 0
    assert "新增 1" in capsys.readouterr().out

    store = SemanticAssetStore(pg_engine)
    stored = await store.get_asset(AssetType.DOMAIN, "env_demo")
    assert stored is not None
    assert stored.updated_by == "dotenv_dev"


async def test_cli_end_to_end_with_postgres(
    pg_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_url = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "")
    assert db_url
    monkeypatch.setenv("DATAPILOT_DATABASE_URL", db_url)
    monkeypatch.setenv("DATAPILOT_ACTOR", "cli_bot")

    seed_yaml = tmp_path / "seed.yaml"
    seed_yaml.write_text(
        """
domains:
  - code: realtime
    name: 实时看板
    table_refs:
      - doris_main:tianji_bi.ads_daily
tables:
  - datasource: doris_main
    table_fqn: tianji_bi.ads_daily
    name: 日表
    category: business
    partition_column: stat_date
columns:
  - table_ref: doris_main:tianji_bi.ads_daily
    column_name: stat_date
    name: 统计日期
  - table_ref: doris_main:tianji_bi.ads_daily
    column_name: cost_micros
    name: 花费微美元
metrics:
  - domain_code: realtime
    code: ad_spend
    name: 广告消耗
    unit: USD
    additivity: additive
    kind: single
    routes:
      - table_ref: doris_main:tianji_bi.ads_daily
        expression: SUM(cost_micros) / 1000000.0
""",
        encoding="utf-8",
    )

    # Invoke CLI main() directly in a worker thread to avoid nested event loops.
    rc_dry = await asyncio.to_thread(main, ["import", str(seed_yaml), "--dry-run"])
    assert rc_dry == 0
    assert "预览(dry-run)" in capsys.readouterr().out

    store = SemanticAssetStore(pg_engine)
    assert await store.get_asset(AssetType.DOMAIN, "realtime") is None

    rc_imp = await asyncio.to_thread(main, ["import", str(seed_yaml)])
    assert rc_imp == 0
    assert "已提交" in capsys.readouterr().out

    rc_lint_ok = await asyncio.to_thread(main, ["lint", "--domain", "realtime"])
    assert rc_lint_ok == 0
    assert "红牌 0" in capsys.readouterr().out

    rc_pub = await asyncio.to_thread(main, ["publish", "--domain", "realtime"])
    assert rc_pub == 0
    assert "v1" in capsys.readouterr().out

    rc_impact = await asyncio.to_thread(
        main, ["impact", "--type", "table", "--target", "doris_main:tianji_bi.ads_daily"]
    )
    assert rc_impact == 0
    assert "realtime|ad_spend" in capsys.readouterr().out

    out_yaml = tmp_path / "exported.yaml"
    rc_exp = await asyncio.to_thread(
        main, ["export", "--domain", "realtime", "--output", str(out_yaml)]
    )
    assert rc_exp == 0
    assert out_yaml.exists()

    rc_rb = await asyncio.to_thread(main, ["rollback", "--domain", "realtime", "--version", "1"])
    assert rc_rb == 0
    assert "回滚成功" in capsys.readouterr().out

    # Trigger a lint error (privacy column value anchor) -> lint exits 1.
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(
            table_ref="doris_main:tianji_bi.ads_daily",
            column_name="phone",
            name="手机号",
            privacy="pii",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.VALUE_ANCHOR,
        ValueAnchorAsset(
            table_ref="doris_main:tianji_bi.ads_daily",
            column_name="phone",
            raw_value="1",
            label="bad",
        ),
        actor="alice",
    )
    rc_lint_err = await asyncio.to_thread(main, ["lint", "--domain", "realtime"])
    assert rc_lint_err == 1
    assert "[ERROR]" in capsys.readouterr().out


def test_cli_generate_key_works_without_db_and_forbids_plaintext_password_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("DATAPILOT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATAPILOT_ACTOR", raising=False)

    assert main(["generate-key"]) == 0
    key_out = capsys.readouterr().out.strip()
    assert PasswordCipher([key_out]).decrypt(PasswordCipher([key_out]).encrypt("ok")) == "ok"

    # Plaintext --password CLI flag must not exist.
    with pytest.raises(SystemExit):
        main(
            [
                "datasource-set",
                "--code",
                "d",
                "--name",
                "n",
                "--engine",
                "doris",
                "--host",
                "127.0.0.1",
                "--port",
                "9030",
                "--database",
                "db",
                "--username",
                "u",
                "--password",
                "leaked",
            ]
        )


async def test_cli_datasource_sync_and_watermark_commands(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_url = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "")
    assert db_url
    secret_pw = "cli-hidden-warehouse-secret"
    monkeypatch.setenv("DATAPILOT_DATABASE_URL", db_url)
    monkeypatch.setenv("DATAPILOT_ACTOR", "cli_admin")
    monkeypatch.setenv(SECRET_KEYS_ENV, generate_fernet_key())
    monkeypatch.setenv("TEST_DS_PW", secret_pw)

    rc_set = await asyncio.to_thread(
        main,
        [
            "datasource-set",
            "--code",
            "doris_main",
            "--name",
            "Doris主仓",
            "--engine",
            "doris",
            "--host",
            "127.0.0.1",
            "--port",
            "19030",
            "--database",
            "tianji_bi",
            "--username",
            "dp_ro",
            "--password-env",
            "TEST_DS_PW",
            "--query-timeout",
            "20",
        ],
    )
    assert rc_set == 0
    set_out = capsys.readouterr().out
    assert "doris_main" in set_out
    assert secret_pw not in set_out

    rc_list = await asyncio.to_thread(main, ["datasource-list"])
    assert rc_list == 0
    list_out = capsys.readouterr().out
    assert "doris_main" in list_out
    assert secret_pw not in list_out

    rc_dis = await asyncio.to_thread(main, ["datasource-disable", "--code", "doris_main"])
    assert rc_dis == 0
    assert "disabled" in capsys.readouterr().out

    rc_en = await asyncio.to_thread(main, ["datasource-enable", "--code", "doris_main"])
    assert rc_en == 0
    assert "active" in capsys.readouterr().out

    # sync without any table/prefix/all-tables filter must fail with exit code 1.
    rc_bad_sync = await asyncio.to_thread(main, ["sync", "--datasource", "doris_main", "--dry-run"])
    assert rc_bad_sync == 1
    assert "all_tables" in capsys.readouterr().err

    # Patch create_warehouse_adapter in store module for offline CLI sync & watermark test.
    class _CliStubAdapter(WarehouseAdapter):
        engine_type = "doris"

        def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
            return None

        def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
            return database or self._config.database_name

        def _check_cost_sync(
            self,
            database: str,
            safe_sql: str,
            config: CostCheckConfig,
            *,
            single_row_cross_join_safe: bool,
            safe_cross_join_count: int | None = None,
        ) -> CostCheckResult:
            del database, safe_sql, config, single_row_cross_join_safe, safe_cross_join_count
            return CostCheckResult(passed=True)

        def _inspect_tables_sync(
            self,
            database: str,
            tables: tuple[str, ...],
            prefixes: tuple[str, ...],
            all_tables: bool,
        ) -> list[PhysicalTableSchema]:
            return [
                PhysicalTableSchema(
                    database_name="tianji_bi",
                    table_name="ads_cli",
                    comment="CLI测试表",
                    columns=(
                        PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
                    ),
                    key_model="UNIQUE_KEY",
                    key_columns=("stat_date",),
                    partition_column="stat_date",
                )
            ]

        async def probe_max_value(
            self,
            *,
            partition_column: str,
            database: str | None = None,
            table_name: str | None = None,
            view_sql: str | None = None,
            catalog: str | None = None,
        ) -> Any:
            return "2026-12-26"

    monkeypatch.setattr(
        "datapilot.semantic.warehouse_store.create_warehouse_adapter",
        lambda cfg: _CliStubAdapter(cfg),
    )

    rc_sync_dry = await asyncio.to_thread(
        main, ["sync", "--datasource", "doris_main", "--prefix", "ads_", "--dry-run"]
    )
    assert rc_sync_dry == 0
    assert "预览(dry-run)" in capsys.readouterr().out
    store = SemanticAssetStore(pg_engine)
    assert await store.get_asset(AssetType.TABLE, "doris_main:tianji_bi.ads_cli") is None

    rc_sync = await asyncio.to_thread(
        main, ["sync", "--datasource", "doris_main", "--prefix", "ads_"]
    )
    assert rc_sync == 0
    assert "已提交" in capsys.readouterr().out

    rc_wm = await asyncio.to_thread(main, ["watermark", "--table", "doris_main:tianji_bi.ads_cli"])
    assert rc_wm == 0
    assert "2026-12-26" in capsys.readouterr().out


async def test_cli_probe_join_smoke_and_drift_commands(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_url = os.environ.get("DATAPILOT_TEST_DATABASE_URL", "")
    assert db_url
    monkeypatch.setenv("DATAPILOT_DATABASE_URL", db_url)
    monkeypatch.setenv("DATAPILOT_ACTOR", "cli_admin")
    monkeypatch.setenv(SECRET_KEYS_ENV, generate_fernet_key())

    state = {"include_cost": True, "dup_right": True}

    class _ProbeCliAdapter(WarehouseAdapter):
        engine_type = "doris"

        def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
            return None

        def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
            return database or self._config.database_name

        def _check_cost_sync(
            self,
            database: str,
            safe_sql: str,
            config: CostCheckConfig,
            *,
            single_row_cross_join_safe: bool,
            safe_cross_join_count: int | None = None,
        ) -> CostCheckResult:
            del database, safe_sql, config, single_row_cross_join_safe, safe_cross_join_count
            return CostCheckResult(passed=True)

        def _current_cols(self) -> tuple[PhysicalColumnInfo, ...]:
            cols = [
                PhysicalColumnInfo("stat_date", "date", "date", False, True, "日期"),
                PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目"),
            ]
            if state["include_cost"]:
                cols.append(
                    PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "花费")
                )
            return tuple(cols)

        def _inspect_tables_sync(
            self,
            database: str,
            tables: tuple[str, ...],
            prefixes: tuple[str, ...],
            all_tables: bool,
        ) -> list[PhysicalTableSchema]:
            return [
                PhysicalTableSchema(
                    database_name="tianji_bi",
                    table_name="ads_cli",
                    comment="广告表",
                    columns=self._current_cols(),
                    key_model="UNIQUE_KEY",
                    key_columns=("stat_date", "project_id"),
                    partition_column="stat_date",
                )
            ]

        async def probe_max_value(
            self,
            *,
            partition_column: str,
            database: str | None = None,
            table_name: str | None = None,
            view_sql: str | None = None,
            catalog: str | None = None,
        ) -> Any:
            return "2026-12-26"

        async def fetch_rows(
            self,
            sql: str,
            params: Any = None,
            *,
            max_rows: int = 20,
            database: str | None = None,
            catalog: str | None = None,
        ) -> list[dict[str, Any]]:
            if "HAVING COUNT(*) > 1" in sql:
                return [{"project_id": 101, "dup_cnt": 2}]
            if "AS distinct_keys" in sql:
                return [
                    {
                        "total_rows": 10,
                        "null_key_rows": 0,
                        "distinct_keys": 8 if state["dup_right"] else 10,
                    }
                ]
            return [{"metric_value": 88.5, "row_count": 12}]

        async def fetch_table_column_signatures(
            self,
            *,
            table_names: Any,
            database: str | None = None,
            catalog: str | None = None,
        ) -> dict[str, tuple[tuple[str, str, str], ...]]:
            return {
                "ads_cli": tuple(
                    (c.column_name, c.data_type, c.raw_type) for c in self._current_cols()
                )
            }

    monkeypatch.setattr(
        "datapilot.semantic.warehouse_store.create_warehouse_adapter",
        lambda cfg: _ProbeCliAdapter(cfg),
    )

    assert (
        await asyncio.to_thread(
            main,
            [
                "datasource-set",
                "--code",
                "doris_main",
                "--name",
                "Doris主仓",
                "--engine",
                "doris",
                "--host",
                "127.0.0.1",
                "--port",
                "19030",
                "--database",
                "tianji_bi",
                "--username",
                "dp_ro",
                "--empty-password",
            ],
        )
        == 0
    )
    assert (
        await asyncio.to_thread(main, ["sync", "--datasource", "doris_main", "--table", "ads_cli"])
        == 0
    )
    capsys.readouterr()

    store = SemanticAssetStore(pg_engine)
    ads_ref = "doris_main:tianji_bi.ads_cli"
    proj = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.proj_cli",
        name="项目维表",
        category="dictionary",
    )
    await store.upsert_asset(AssetType.TABLE, proj, actor="cli_admin")
    join = JoinAsset(
        left_table_ref=ads_ref,
        right_table_ref=proj.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        cardinality="many_to_one",
    )
    await store.upsert_asset(AssetType.JOIN, join, actor="cli_admin")
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时投放", table_refs=[ads_ref]),
        actor="cli_admin",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告花费",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=ads_ref, expression="SUM(cost_micros) / 1000000.0")],
        ),
        actor="cli_admin",
    )

    # 1) probe-join conflict returns exit code 1; clean key returns 0.
    join_key = compute_asset_key(join)
    rc_bad = await asyncio.to_thread(main, ["probe-join", "--join-key", join_key])
    assert rc_bad == 1
    bad_out = capsys.readouterr().out
    assert "CONFLICT" in bad_out
    assert "101" in bad_out

    state["dup_right"] = False
    rc_ok = await asyncio.to_thread(main, ["probe-join", "--join-key", join_key])
    assert rc_ok == 0
    assert "OK" in capsys.readouterr().out

    # 2) smoke previews new metric with 1-day partition value.
    rc_smoke = await asyncio.to_thread(main, ["smoke", "--domain", "realtime"])
    assert rc_smoke == 0
    smoke_out = capsys.readouterr().out
    assert "ad_spend" in smoke_out
    assert "88.5" in smoke_out

    # 3) publish, drop cost_micros, run drift-check & drift-list.
    assert await asyncio.to_thread(main, ["publish", "--domain", "realtime"]) == 0
    capsys.readouterr()

    state["include_cost"] = False
    rc_drift = await asyncio.to_thread(main, ["drift-check", "--datasource", "doris_main"])
    assert rc_drift == 0
    drift_out = capsys.readouterr().out
    assert "realtime|ad_spend" in drift_out

    rc_list = await asyncio.to_thread(main, ["drift-list", "--domain", "realtime"])
    assert rc_list == 0
    list_out = capsys.readouterr().out
    assert "INCOMPATIBLE" in list_out
    assert "cost_micros" in list_out
