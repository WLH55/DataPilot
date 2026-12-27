"""Pure offline YAML import/diff/export logic for semantic assets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from yaml.constructor import ConstructorError

from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    SemanticAsset,
    asset_type_of,
    compute_asset_key,
    validate_asset,
)
from datapilot.semantic.errors import YamlImportError
from datapilot.semantic.release import AssetRecord

SECTION_TO_ASSET_TYPE: tuple[tuple[str, AssetType], ...] = (
    ("domains", AssetType.DOMAIN),
    ("tables", AssetType.TABLE),
    ("columns", AssetType.COLUMN),
    ("value_anchors", AssetType.VALUE_ANCHOR),
    ("joins", AssetType.JOIN),
    ("metrics", AssetType.METRIC),
    ("rules", AssetType.RULE),
    ("verified_queries", AssetType.VERIFIED_QUERY),
)
_SECTION_MAP: dict[str, AssetType] = dict(SECTION_TO_ASSET_TYPE)
_TYPE_TO_SECTION: dict[AssetType, str] = {atype: sec for sec, atype in SECTION_TO_ASSET_TYPE}


@dataclass(frozen=True, slots=True)
class YamlAssetItem:
    """Validated semantic asset parsed from a YAML file with optional explicit status."""

    asset_type: AssetType
    asset_key: str
    asset: SemanticAsset
    status: AssetStatus | None
    source: str


@dataclass(frozen=True, slots=True)
class UpdatedAssetDiff:
    """Content difference detected for an existing asset."""

    item: YamlAssetItem
    changed_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StatusChangeDiff:
    """Explicit status transition requested by YAML."""

    item: YamlAssetItem
    old_status: AssetStatus
    new_status: AssetStatus


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """Dry-run or apply execution plan for incremental YAML import."""

    created: tuple[YamlAssetItem, ...] = ()
    updated: tuple[UpdatedAssetDiff, ...] = ()
    status_changes: tuple[StatusChangeDiff, ...] = ()
    unchanged: tuple[YamlAssetItem, ...] = ()
    disabled_warnings: tuple[YamlAssetItem, ...] = ()


def _collect_yaml_files(source: Path) -> list[tuple[Path, str]]:
    if not source.exists():
        raise YamlImportError(f"YAML 路径不存在: {source}", issues=(str(source),))
    if source.is_file():
        return [(source, source.name)]
    if source.is_dir():
        files = sorted(
            (p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in {".yaml", ".yml"}),
            key=lambda p: p.relative_to(source).as_posix(),
        )
        return [(p, p.relative_to(source).as_posix()) for p in files]
    raise YamlImportError(f"不支持的 YAML 输入路径: {source}", issues=(str(source),))


def _format_validation_issue(label: str, exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        return f"{label}: {details}"
    return f"{label}: {exc}"


class _NoDuplicateSafeLoader(yaml.SafeLoader):
    """SafeLoader subclass that rejects duplicate mapping keys instead of overwriting."""


def _construct_unique_mapping(
    loader: _NoDuplicateSafeLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_NoDuplicateSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _parse_yaml_sources(sources: Sequence[tuple[str, str]]) -> list[YamlAssetItem]:
    items: list[YamlAssetItem] = []
    seen: dict[tuple[AssetType, str], str] = {}
    issues: list[str] = []

    for label, raw_text in sources:
        try:
            raw_doc: Any = yaml.load(raw_text, Loader=_NoDuplicateSafeLoader)  # noqa: S506
        except yaml.YAMLError as exc:
            issues.append(f"{label}: YAML 读取/解析失败: {exc}")
            continue

        if raw_doc is None:
            continue
        if not isinstance(raw_doc, Mapping):
            issues.append(f"{label}: 顶层必须是映射对象 (mapping)")
            continue

        for section_name, section_items in raw_doc.items():
            if not isinstance(section_name, str) or section_name not in _SECTION_MAP:
                issues.append(f"{label}: 未知顶层段名 '{section_name}'")
                continue
            if section_items is None:
                continue
            if not isinstance(section_items, list):
                issues.append(f"{label}.{section_name}: 段内容必须是列表")
                continue

            asset_type = _SECTION_MAP[section_name]
            for idx, entry in enumerate(section_items):
                entry_label = f"{label}.{section_name}[{idx}]"
                if not isinstance(entry, Mapping):
                    issues.append(f"{entry_label}: 条目必须是映射对象")
                    continue

                payload = dict(entry)
                explicit_status: AssetStatus | None = None
                if "status" in payload:
                    raw_status = payload.pop("status")
                    if raw_status not in ("active", "disabled"):
                        issues.append(
                            f"{entry_label}: status 必须是 'active' 或 'disabled'，"
                            f"收到 {raw_status!r}"
                        )
                        continue
                    explicit_status = raw_status

                try:
                    asset = validate_asset(asset_type, payload, ignore_extra=False)
                except (ValidationError, ValueError) as exc:
                    issues.append(_format_validation_issue(entry_label, exc))
                    continue

                asset_key = compute_asset_key(asset)
                identity = (asset_type, asset_key)
                if identity in seen:
                    issues.append(
                        f"{entry_label}: 重复的资产身份证 {asset_type.value}|{asset_key} "
                        f"(与 {seen[identity]} 冲突)"
                    )
                    continue
                seen[identity] = entry_label
                items.append(
                    YamlAssetItem(
                        asset_type=asset_type,
                        asset_key=asset_key,
                        asset=asset,
                        status=explicit_status,
                        source=entry_label,
                    )
                )

    if issues:
        raise YamlImportError(
            f"YAML 校验失败，共 {len(issues)} 个问题",
            issues=issues,
        )
    return items


def parse_yaml_assets(raw_text: str, *, source_name: str = "<upload>") -> list[YamlAssetItem]:
    """Parse, strictly validate, and deduplicate semantic assets from an in-memory YAML string."""
    return _parse_yaml_sources([(source_name, raw_text)])


def load_yaml_assets(source: Path) -> list[YamlAssetItem]:
    """Load, strictly validate, and deduplicate semantic assets from a YAML file or directory."""
    files = _collect_yaml_files(source)
    sources: list[tuple[str, str]] = []
    read_issues: list[str] = []
    for file_path, label in files:
        try:
            sources.append((label, file_path.read_text(encoding="utf-8")))
        except OSError as exc:
            read_issues.append(f"{label}: YAML 读取/解析失败: {exc}")
    if read_issues:
        raise YamlImportError(
            f"YAML 校验失败，共 {len(read_issues)} 个问题",
            issues=read_issues,
        )
    return _parse_yaml_sources(sources)


def plan_yaml_import(
    items: Sequence[YamlAssetItem],
    existing_by_key: Mapping[tuple[AssetType, str], AssetRecord],
) -> ImportPlan:
    """Compute an incremental diff plan without mutating storage."""
    created: list[YamlAssetItem] = []
    updated: list[UpdatedAssetDiff] = []
    status_changes: list[StatusChangeDiff] = []
    unchanged: list[YamlAssetItem] = []
    disabled_warnings: list[YamlAssetItem] = []

    for item in items:
        existing = existing_by_key.get((item.asset_type, item.asset_key))
        if existing is None:
            created.append(item)
            continue

        new_data = item.asset.model_dump(mode="json")
        old_data = existing.asset.model_dump(mode="json")
        changed_fields = tuple(
            sorted(
                field
                for field in (set(new_data) | set(old_data))
                if new_data.get(field) != old_data.get(field)
            )
        )
        content_changed = bool(changed_fields)
        status_changed = item.status is not None and item.status != existing.status

        if existing.status == "disabled" and item.status is None:
            disabled_warnings.append(item)
        if content_changed:
            updated.append(UpdatedAssetDiff(item=item, changed_fields=changed_fields))
        if status_changed and item.status is not None:
            status_changes.append(
                StatusChangeDiff(
                    item=item,
                    old_status=existing.status,
                    new_status=item.status,
                )
            )
        if not content_changed and not status_changed:
            unchanged.append(item)

    return ImportPlan(
        created=tuple(created),
        updated=tuple(updated),
        status_changes=tuple(status_changes),
        unchanged=tuple(unchanged),
        disabled_warnings=tuple(disabled_warnings),
    )


def dump_domain_yaml(records: Sequence[AssetRecord], *, include_disabled: bool = False) -> str:
    """Serialize module assets into a deterministic, human-readable 8-section YAML string."""
    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {
        section: [] for section, _ in SECTION_TO_ASSET_TYPE
    }
    for rec in records:
        if rec.status != "active" and not include_disabled:
            continue
        section = _TYPE_TO_SECTION[asset_type_of(rec.asset)]
        data = rec.asset.model_dump(mode="json")
        if include_disabled and rec.status == "disabled":
            data["status"] = "disabled"
        grouped[section].append((compute_asset_key(rec.asset), data))

    doc: dict[str, list[dict[str, Any]]] = {}
    for section, _ in SECTION_TO_ASSET_TYPE:
        entries = grouped[section]
        if not entries:
            continue
        entries.sort(key=lambda pair: pair[0])
        doc[section] = [data for _, data in entries]

    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
