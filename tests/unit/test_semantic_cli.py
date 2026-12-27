"""Tests for the thin semantic governance CLI."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key
from datapilot.data.adapters import PhysicalColumnInfo, PhysicalTableSchema, WarehouseAdapter
from datapilot.semantic.assets import AssetType, ColumnAsset, ValueAnchorAsset
from datapilot.semantic.cli import main
from datapilot.semantic.store import SemanticAssetStore


def test_cli_missing_db_url_and_actor_return_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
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

        def _configure_session(self, conn: Any) -> None:
            return None

        def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
            return database or self._config.database_name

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
