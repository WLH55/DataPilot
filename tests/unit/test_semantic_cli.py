"""Tests for the thin semantic governance CLI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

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
    import asyncio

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
