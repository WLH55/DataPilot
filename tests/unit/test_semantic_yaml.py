"""Offline unit tests for YAML incremental import planning and deterministic export."""

from __future__ import annotations

from pathlib import Path

import pytest

from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    RuleAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.errors import YamlImportError
from datapilot.semantic.release import AssetRecord
from datapilot.semantic.yaml_io import dump_domain_yaml, load_yaml_assets, plan_yaml_import

T_ADS = "doris_main:tianji_bi.ads_daily"


def test_load_yaml_directory_and_plan_diffs(tmp_path: Path) -> None:
    (tmp_path / "a_empty.yml").write_text("", encoding="utf-8")
    (tmp_path / "b_core.yaml").write_text(
        """
domains:
  - code: realtime
    name: 实时看板
    table_refs:
      - doris_main:tianji_bi.ads_daily
rules:
  - domain_code: realtime
    code: r_keep
    name: 保留规则
    description: 不变
  - domain_code: realtime
    code: r_disabled_edit
    name: 旧规则改备注
    description: 新备注
  - domain_code: realtime
    code: r_reactivate
    name: 恢复规则
    description: 恢复
    status: active
""",
        encoding="utf-8",
    )

    items = load_yaml_assets(tmp_path)
    assert len(items) == 4

    existing = {
        (AssetType.RULE, "realtime|r_keep"): AssetRecord(
            RuleAsset(domain_code="realtime", code="r_keep", name="保留规则", description="不变"),
            status="active",
        ),
        (AssetType.RULE, "realtime|r_disabled_edit"): AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="r_disabled_edit",
                name="旧规则改备注",
                description="旧备注",
            ),
            status="disabled",
        ),
        (AssetType.RULE, "realtime|r_reactivate"): AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="r_reactivate",
                name="恢复规则",
                description="恢复",
            ),
            status="disabled",
        ),
        (AssetType.RULE, "realtime|r_outside"): AssetRecord(
            RuleAsset(domain_code="realtime", code="r_outside", name="文件外", description="不动"),
            status="active",
        ),
    }

    plan = plan_yaml_import(items, existing)
    assert [i.asset_key for i in plan.created] == ["realtime"]
    assert [(u.item.asset_key, u.changed_fields) for u in plan.updated] == [
        ("realtime|r_disabled_edit", ("description",))
    ]
    assert [(s.item.asset_key, s.old_status, s.new_status) for s in plan.status_changes] == [
        ("realtime|r_reactivate", "disabled", "active")
    ]
    assert [i.asset_key for i in plan.unchanged] == ["realtime|r_keep"]
    assert [i.asset_key for i in plan.disabled_warnings] == ["realtime|r_disabled_edit"]


def test_load_yaml_rejects_unknown_section_bad_status_and_duplicates(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text(
        """
unknown_section: []
rules:
  - domain_code: realtime
    code: r1
    name: R1
    description: desc
    status: archived
""",
        encoding="utf-8",
    )
    with pytest.raises(YamlImportError) as exc_info:
        load_yaml_assets(bad_file)
    assert any("unknown_section" in msg for msg in exc_info.value.issues)
    assert any("archived" in msg for msg in exc_info.value.issues)

    dup_dir = tmp_path / "dups"
    dup_dir.mkdir()
    content = """
rules:
  - domain_code: realtime
    code: dup
    name: 重复
    description: desc
"""
    (dup_dir / "1.yaml").write_text(content, encoding="utf-8")
    (dup_dir / "2.yml").write_text(content, encoding="utf-8")
    with pytest.raises(YamlImportError) as dup_exc:
        load_yaml_assets(dup_dir)
    assert any("重复的资产身份证" in msg for msg in dup_exc.value.issues)


def test_dump_domain_yaml_round_trip_and_disabled_flag(tmp_path: Path) -> None:
    records = [
        AssetRecord(DomainAsset(code="realtime", name="实时看板", table_refs=[T_ADS])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="日表",
                category="business",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="asset_type", name="素材类型")),
        AssetRecord(
            ValueAnchorAsset(table_ref=T_ADS, column_name="asset_type", raw_value="2", label="视频")
        ),
        AssetRecord(
            RuleAsset(domain_code="realtime", code="old", name="停用规则", description="old"),
            status="disabled",
        ),
    ]

    active_yaml = dump_domain_yaml(records, include_disabled=False)
    assert "停用规则" not in active_yaml
    assert "status:" not in active_yaml
    assert "实时看板" in active_yaml  # Unicode preserved

    active_path = tmp_path / "export_active.yaml"
    active_path.write_text(active_yaml, encoding="utf-8")
    reloaded = load_yaml_assets(active_path)
    existing = {(AssetType.DOMAIN, "realtime"): records[0]}
    for rec in records[1:4]:
        from datapilot.semantic.assets import asset_type_of, compute_asset_key

        existing[(asset_type_of(rec.asset), compute_asset_key(rec.asset))] = rec
    plan = plan_yaml_import(reloaded, existing)
    assert plan.created == ()
    assert plan.updated == ()
    assert plan.status_changes == ()
    assert len(plan.unchanged) == 4

    all_yaml = dump_domain_yaml(records, include_disabled=True)
    assert "status: disabled" in all_yaml


def test_load_yaml_rejects_duplicate_mapping_keys(tmp_path: Path) -> None:
    dup_key_file = tmp_path / "dup_keys.yaml"
    dup_key_file.write_text(
        """
rules:
  - domain_code: realtime
    code: r1
    name: A
    description: d1
rules:
  - domain_code: realtime
    code: r2
    name: B
    description: d2
""",
        encoding="utf-8",
    )
    with pytest.raises(YamlImportError) as exc_info:
        load_yaml_assets(dup_key_file)
    assert any("duplicate key" in msg for msg in exc_info.value.issues)
