"""Pure module-level release packaging logic (offline, zero DB dependency)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from datapilot.semantic.assets import (
    AssetStatus,
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    MetricAsset,
    RuleAsset,
    SemanticAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    compute_asset_key,
    validate_asset,
)
from datapilot.semantic.errors import PublishError

PACKAGE_FORMAT_VERSION = 1


@dataclass(frozen=True, slots=True)
class AssetRecord:
    """In-memory candidate asset row passed into pure release packaging."""

    asset: SemanticAsset
    status: AssetStatus = "active"


class ReleasePackage(BaseModel):
    """Immutable snapshot payload for a published report module."""

    model_config = ConfigDict(extra="forbid")

    format_version: int = PACKAGE_FORMAT_VERSION
    domain: DomainAsset
    tables: list[TableAsset]
    columns: list[ColumnAsset]
    value_anchors: list[ValueAnchorAsset]
    joins: list[JoinAsset]
    metrics: list[MetricAsset]
    rules: list[RuleAsset]
    verified_queries: list[VerifiedQueryAsset]


def _validate_list(asset_type: AssetType, raw_items: Any) -> list[Any]:
    if not isinstance(raw_items, list):
        raise ValueError(f"expected list for {asset_type.value} items")
    return [validate_asset(asset_type, item, ignore_extra=True) for item in raw_items]


def parse_release_package(data: Mapping[str, Any]) -> ReleasePackage:
    """Deserialize a stored snapshot package leniently, ignoring unknown legacy fields."""
    domain = validate_asset(AssetType.DOMAIN, data["domain"], ignore_extra=True)
    assert isinstance(domain, DomainAsset)
    return ReleasePackage(
        format_version=int(data.get("format_version", PACKAGE_FORMAT_VERSION)),
        domain=domain,
        tables=_validate_list(AssetType.TABLE, data.get("tables", [])),
        columns=_validate_list(AssetType.COLUMN, data.get("columns", [])),
        value_anchors=_validate_list(AssetType.VALUE_ANCHOR, data.get("value_anchors", [])),
        joins=_validate_list(AssetType.JOIN, data.get("joins", [])),
        metrics=_validate_list(AssetType.METRIC, data.get("metrics", [])),
        rules=_validate_list(AssetType.RULE, data.get("rules", [])),
        verified_queries=_validate_list(AssetType.VERIFIED_QUERY, data.get("verified_queries", [])),
    )


def build_release_package(
    domain_code: str,
    records: Sequence[AssetRecord],
    *,
    physical_types: Mapping[tuple[str, str], str] | None = None,
) -> ReleasePackage:
    """Pack a module's active edit-area assets into a deterministic ReleasePackage."""
    domain_record = next(
        (
            rec
            for rec in records
            if isinstance(rec.asset, DomainAsset) and rec.asset.code == domain_code
        ),
        None,
    )
    if domain_record is None:
        issue = f"missing domain: {domain_code}"
        raise PublishError(f"无法发布模块 {domain_code}: 模块不存在", issues=(issue,))
    if domain_record.status != "active":
        issue = f"disabled domain: {domain_code}"
        raise PublishError(f"无法发布模块 {domain_code}: 模块已停用", issues=(issue,))

    domain = domain_record.asset
    assert isinstance(domain, DomainAsset)

    table_by_ref: dict[str, AssetRecord] = {
        rec.asset.table_ref: rec for rec in records if isinstance(rec.asset, TableAsset)
    }
    table_issues: list[str] = []
    for ref in domain.table_refs:
        rec = table_by_ref.get(ref)
        if rec is None:
            table_issues.append(f"missing table: {ref}")
        elif rec.status != "active":
            table_issues.append(f"disabled table: {ref}")
    if table_issues:
        joined = ", ".join(table_issues)
        raise PublishError(
            f"无法发布模块 {domain_code}: 绑定表不可用 ({joined})",
            issues=table_issues,
        )

    bound_refs = set(domain.table_refs)
    normalized_types: dict[tuple[str, str], str] = {}
    if physical_types:
        for (t_ref, col_name), dtype in physical_types.items():
            cleaned = dtype.strip()
            if cleaned:
                normalized_types[(t_ref, col_name.casefold())] = cleaned

    tables: list[TableAsset] = []
    columns: list[ColumnAsset] = []
    value_anchors: list[ValueAnchorAsset] = []
    joins: list[JoinAsset] = []
    metrics: list[MetricAsset] = []
    rules: list[RuleAsset] = []
    verified_queries: list[VerifiedQueryAsset] = []

    for rec in records:
        if rec.status != "active":
            continue
        asset = rec.asset
        if isinstance(asset, TableAsset) and asset.table_ref in bound_refs:
            tables.append(asset)
        elif isinstance(asset, ColumnAsset) and asset.table_ref in bound_refs:
            if not asset.data_type and normalized_types:
                inferred_type = normalized_types.get(
                    (asset.table_ref, asset.column_name.casefold())
                )
                if inferred_type is not None:
                    asset = asset.model_copy(update={"data_type": inferred_type})
            columns.append(asset)
        elif isinstance(asset, ValueAnchorAsset) and asset.table_ref in bound_refs:
            value_anchors.append(asset)
        elif (
            isinstance(asset, JoinAsset)
            and asset.scope in (None, domain_code)
            and asset.left_table_ref in bound_refs
            and asset.right_table_ref in bound_refs
        ):
            joins.append(asset)
        elif (
            isinstance(asset, (SingleMetricAsset, CompositeMetricAsset))
            and asset.domain_code == domain_code
        ):
            metrics.append(asset)
        elif isinstance(asset, RuleAsset) and asset.domain_code == domain_code:
            rules.append(asset)
        elif isinstance(asset, VerifiedQueryAsset) and asset.domain_code == domain_code:
            verified_queries.append(asset)

    return ReleasePackage(
        format_version=PACKAGE_FORMAT_VERSION,
        domain=domain,
        tables=sorted(tables, key=compute_asset_key),
        columns=sorted(columns, key=compute_asset_key),
        value_anchors=sorted(value_anchors, key=compute_asset_key),
        joins=sorted(joins, key=compute_asset_key),
        metrics=sorted(metrics, key=compute_asset_key),
        rules=sorted(rules, key=compute_asset_key),
        verified_queries=sorted(verified_queries, key=compute_asset_key),
    )
