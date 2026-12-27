"""Pure offline read-only impact analysis for semantic assets."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from datapilot.core.errors import NotFoundError
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    asset_type_of,
    compute_asset_key,
)
from datapilot.semantic.linter import (
    extract_single_table_columns,
    extract_table_refs,
    parse_safe_expression,
)
from datapilot.semantic.release import AssetRecord


@dataclass(frozen=True, slots=True)
class ImpactItem:
    """One active downstream asset affected by modifying or disabling a target."""

    asset_type: AssetType
    asset_key: str
    domain_code: str | None
    reason: str
    direct: bool


@dataclass(frozen=True, slots=True)
class ImpactReport:
    """Deterministic impact report for a target table, column, or metric."""

    target_type: AssetType
    target_key: str
    items: tuple[ImpactItem, ...]


def _split_table_fqn(table_ref: str) -> tuple[str, str | None, str]:
    table_fqn = table_ref.split(":", 1)[1].casefold()
    if "." in table_fqn:
        db, short = table_fqn.rsplit(".", 1)
        return table_fqn, db, short
    return table_fqn, None, table_fqn


def _expr_references_column(
    expr_sql: str | None,
    col_lower: str,
    table_ref: str,
) -> bool:
    if expr_sql is None or not expr_sql.strip():
        return False
    try:
        node = parse_safe_expression(expr_sql)
    except ValueError:
        return False
    return col_lower in extract_single_table_columns(node, table_ref)


def _record_item(
    found: dict[tuple[AssetType, str], ImpactItem],
    item: ImpactItem,
) -> None:
    key = (item.asset_type, item.asset_key)
    existing = found.get(key)
    if existing is None or (item.direct and not existing.direct):
        found[key] = item


def _propagate_metric_dependents(
    seed_metrics: Sequence[tuple[str, str]],
    *,
    seed_is_direct_trigger: bool,
    target_identity: tuple[AssetType, str],
    composites_by_dep: Mapping[tuple[str, str], Sequence[CompositeMetricAsset]],
    rules_by_metric: Mapping[tuple[str, str], Sequence[RuleAsset]],
    found: dict[tuple[AssetType, str], ImpactItem],
) -> None:
    visited: set[tuple[str, str]] = set(seed_metrics)
    queue: deque[tuple[str, str, bool]] = deque(
        (domain_code, code, seed_is_direct_trigger) for domain_code, code in seed_metrics
    )

    while queue:
        domain_code, metric_code, is_direct = queue.popleft()
        for rule in rules_by_metric.get((domain_code, metric_code), ()):
            r_key = compute_asset_key(rule)
            if (AssetType.RULE, r_key) != target_identity:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.RULE,
                        asset_key=r_key,
                        domain_code=rule.domain_code,
                        reason=(
                            f"绑定指标 {metric_code}"
                            if is_direct
                            else f"绑定受波及指标 {metric_code}"
                        ),
                        direct=is_direct,
                    ),
                )
        for comp in composites_by_dep.get((domain_code, metric_code), ()):
            c_key = compute_asset_key(comp)
            if (AssetType.METRIC, c_key) == target_identity:
                continue
            _record_item(
                found,
                ImpactItem(
                    asset_type=AssetType.METRIC,
                    asset_key=c_key,
                    domain_code=comp.domain_code,
                    reason=(
                        f"依赖子指标 {metric_code}" if is_direct else f"传递依赖指标 {metric_code}"
                    ),
                    direct=is_direct,
                ),
            )
            next_pair = (comp.domain_code, comp.code)
            if next_pair not in visited:
                visited.add(next_pair)
                queue.append((comp.domain_code, comp.code, False))


def analyze_impact_records(
    target_type: AssetType,
    target_key: str,
    records: Sequence[AssetRecord],
) -> ImpactReport:
    """Analyze active downstream assets affected by changing/disabling one target asset."""
    target_identity = (target_type, target_key)
    exists = any(
        (asset_type_of(rec.asset), compute_asset_key(rec.asset)) == target_identity
        for rec in records
    )
    if not exists:
        raise NotFoundError(f"asset not found: {target_type.value}|{target_key}")

    active_assets = [
        rec.asset
        for rec in records
        if rec.status == "active"
        and (asset_type_of(rec.asset), compute_asset_key(rec.asset)) != target_identity
    ]

    composites_by_dep: dict[tuple[str, str], list[CompositeMetricAsset]] = defaultdict(list)
    rules_by_metric: dict[tuple[str, str], list[RuleAsset]] = defaultdict(list)
    domain_by_code: dict[str, DomainAsset] = {}
    for asset in active_assets:
        if isinstance(asset, DomainAsset):
            domain_by_code[asset.code] = asset
        elif isinstance(asset, CompositeMetricAsset):
            for dep in asset.depends_on_metrics:
                composites_by_dep[(asset.domain_code, dep)].append(asset)
        elif isinstance(asset, RuleAsset):
            for m_code in asset.bound_metric_codes:
                rules_by_metric[(asset.domain_code, m_code)].append(asset)

    found: dict[tuple[AssetType, str], ImpactItem] = {}

    if target_type is AssetType.TABLE:
        target_fqn, target_db, target_short = _split_table_fqn(target_key)
        seed_metrics: list[tuple[str, str]] = []

        for asset in active_assets:
            if isinstance(asset, DomainAsset) and target_key in asset.table_refs:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.DOMAIN,
                        asset_key=asset.code,
                        domain_code=asset.code,
                        reason=f"绑定表 {target_key}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, ColumnAsset) and asset.table_ref == target_key:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.COLUMN,
                        asset_key=compute_asset_key(asset),
                        domain_code=None,
                        reason=f"所属表 {target_key}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, ValueAnchorAsset) and asset.table_ref == target_key:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.VALUE_ANCHOR,
                        asset_key=compute_asset_key(asset),
                        domain_code=None,
                        reason=f"所属表 {target_key}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, JoinAsset) and (
                asset.left_table_ref == target_key or asset.right_table_ref == target_key
            ):
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.JOIN,
                        asset_key=compute_asset_key(asset),
                        domain_code=asset.scope,
                        reason=f"关联表 {target_key}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, SingleMetricAsset) and any(
                r.table_ref == target_key for r in asset.routes
            ):
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.METRIC,
                        asset_key=compute_asset_key(asset),
                        domain_code=asset.domain_code,
                        reason=f"计算路由引用表 {target_key}",
                        direct=True,
                    ),
                )
                seed_metrics.append((asset.domain_code, asset.code))
            elif isinstance(asset, CompositeMetricAsset) and target_key in asset.depends_on_tables:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.METRIC,
                        asset_key=compute_asset_key(asset),
                        domain_code=asset.domain_code,
                        reason=f"依赖表 {target_key}",
                        direct=True,
                    ),
                )
                seed_metrics.append((asset.domain_code, asset.code))
            elif isinstance(asset, RuleAsset) and target_key in asset.bound_table_refs:
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.RULE,
                        asset_key=compute_asset_key(asset),
                        domain_code=asset.domain_code,
                        reason=f"绑定表 {target_key}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, VerifiedQueryAsset):
                dom = domain_by_code.get(asset.domain_code)
                bound_refs = set(dom.table_refs) if dom is not None else set()
                has_same_fqn_other_ds = any(
                    ref != target_key and ref.split(":", 1)[1].casefold() == target_fqn
                    for ref in bound_refs
                )
                matched = False
                for sql_db, sql_tbl in extract_table_refs(asset.sql):
                    if sql_tbl != target_short:
                        continue
                    if target_key in bound_refs:
                        if sql_db is None or (target_db is not None and sql_db == target_db):
                            matched = True
                            break
                        if target_db is None and sql_db is None:
                            matched = True
                            break
                    elif (
                        not has_same_fqn_other_ds and target_db is not None and sql_db == target_db
                    ):
                        matched = True
                        break
                if matched:
                    _record_item(
                        found,
                        ImpactItem(
                            asset_type=AssetType.VERIFIED_QUERY,
                            asset_key=compute_asset_key(asset),
                            domain_code=asset.domain_code,
                            reason=f"SQL 引用表 {target_key}",
                            direct=True,
                        ),
                    )

        _propagate_metric_dependents(
            seed_metrics,
            seed_is_direct_trigger=False,
            target_identity=target_identity,
            composites_by_dep=composites_by_dep,
            rules_by_metric=rules_by_metric,
            found=found,
        )

    elif target_type is AssetType.COLUMN:
        table_ref, col_name = target_key.rsplit("|", 1)
        col_lower = col_name.casefold()
        seed_metrics = []

        for asset in active_assets:
            if isinstance(asset, TableAsset) and asset.table_ref == table_ref:
                if asset.partition_column == col_name:
                    _record_item(
                        found,
                        ImpactItem(
                            asset_type=AssetType.TABLE,
                            asset_key=asset.table_ref,
                            domain_code=None,
                            reason=f"partition_column 引用列 {col_name}",
                            direct=True,
                        ),
                    )
                elif _expr_references_column(asset.default_filter, col_lower, table_ref):
                    _record_item(
                        found,
                        ImpactItem(
                            asset_type=AssetType.TABLE,
                            asset_key=asset.table_ref,
                            domain_code=None,
                            reason=f"default_filter 引用列 {col_name}",
                            direct=True,
                        ),
                    )
            elif (
                isinstance(asset, ValueAnchorAsset)
                and asset.table_ref == table_ref
                and asset.column_name == col_name
            ):
                _record_item(
                    found,
                    ImpactItem(
                        asset_type=AssetType.VALUE_ANCHOR,
                        asset_key=compute_asset_key(asset),
                        domain_code=None,
                        reason=f"所属列 {table_ref}.{col_name}",
                        direct=True,
                    ),
                )
            elif isinstance(asset, JoinAsset):
                hit_left = asset.left_table_ref == table_ref and any(
                    c.left_column == col_name for c in asset.on
                )
                hit_right = asset.right_table_ref == table_ref and any(
                    c.right_column == col_name for c in asset.on
                )
                if hit_left or hit_right:
                    _record_item(
                        found,
                        ImpactItem(
                            asset_type=AssetType.JOIN,
                            asset_key=compute_asset_key(asset),
                            domain_code=asset.scope,
                            reason=f"关联键引用列 {table_ref}.{col_name}",
                            direct=True,
                        ),
                    )
            elif isinstance(asset, SingleMetricAsset):
                hit_metric = any(
                    r.table_ref == table_ref
                    and (
                        col_name in r.dimensions
                        or _expr_references_column(r.expression, col_lower, table_ref)
                        or _expr_references_column(r.filter, col_lower, table_ref)
                    )
                    for r in asset.routes
                )
                if hit_metric:
                    _record_item(
                        found,
                        ImpactItem(
                            asset_type=AssetType.METRIC,
                            asset_key=compute_asset_key(asset),
                            domain_code=asset.domain_code,
                            reason=f"路由引用列 {table_ref}.{col_name}",
                            direct=True,
                        ),
                    )
                    seed_metrics.append((asset.domain_code, asset.code))

        _propagate_metric_dependents(
            seed_metrics,
            seed_is_direct_trigger=False,
            target_identity=target_identity,
            composites_by_dep=composites_by_dep,
            rules_by_metric=rules_by_metric,
            found=found,
        )

    elif target_type is AssetType.METRIC:
        domain_code, metric_code = target_key.split("|", 1)
        _propagate_metric_dependents(
            [(domain_code, metric_code)],
            seed_is_direct_trigger=True,
            target_identity=target_identity,
            composites_by_dep=composites_by_dep,
            rules_by_metric=rules_by_metric,
            found=found,
        )

    ordered = tuple(
        sorted(found.values(), key=lambda i: (not i.direct, i.asset_type.value, i.asset_key))
    )
    return ImpactReport(target_type=target_type, target_key=target_key, items=ordered)
