"""Pure offline static linter and shared sqlglot AST helpers for semantic assets."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError

from datapilot.data.adapters.base import has_executable_comment_or_hint
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    MetricAsset,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    compute_asset_key,
)
from datapilot.semantic.release import AssetRecord

LintSeverity = Literal["error", "warning"]
LintCategory = Literal["reference", "synonym_conflict", "sql_safety", "privacy_and_unit"]

_SQL_DIALECT = "doris"
_ALLOWED_QUERY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)
_FORBIDDEN_SQL_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.TruncateTable,
    exp.Merge,
    exp.Grant,
    exp.Revoke,
    exp.Command,
    exp.Into,
    exp.Set,
    exp.Use,
    exp.LoadData,
    exp.Copy,
    exp.Export,
    exp.Lock,
    exp.Describe,
    exp.Show,
    exp.Hint,
)
_DANGEROUS_FUNCTIONS = frozenset(
    {
        "sleep",
        "benchmark",
        "load_file",
        "sys_exec",
        "sys_eval",
        "pg_sleep",
        "pg_read_file",
        "get_lock",
        "release_lock",
        "is_free_lock",
        "is_used_lock",
    }
)
_RESTRICTED_PRIVACY = frozenset({"pii", "confidential"})
_NONSTANDARD_UNIT_SUGGESTIONS: dict[str, str] = {
    "美元": "'USD'",
    "美金": "'USD'",
    "刀": "'USD'",
    "人民币": "'CNY'",
    "元": "'CNY'",
    "块": "'CNY'",
    "欧元": "'EUR'",
    "英镑": "'GBP'",
    "日元": "'JPY'",
    "百分比": "'%'（若原值已乘100）或 'ratio_0_1'（若原值为0~1小数）",
    "百分数": "'%'（若原值已乘100）或 'ratio_0_1'（若原值为0~1小数）",
    "百分率": "'%'（若原值已乘100）或 'ratio_0_1'（若原值为0~1小数）",
    "次": "'count'",
    "人": "'count'",
    "个": "'count'",
    "条": "'count'",
    "单": "'count'",
    "笔": "'count'",
}
_DISALLOWED_EXPR_CLAUSES = (
    "with_",
    "from_",
    "joins",
    "where",
    "group",
    "having",
    "qualify",
    "order",
    "limit",
    "offset",
    "into",
    "windows",
    "laterals",
    "locks",
)


@dataclass(frozen=True, slots=True)
class LintIssue:
    """One error or warning emitted by static domain linting."""

    severity: LintSeverity
    category: LintCategory
    code: str
    asset_type: AssetType
    asset_key: str
    message: str


@dataclass(frozen=True, slots=True)
class LintReport:
    """Result of linting a single report module before publish."""

    domain_code: str
    issues: tuple[LintIssue, ...]

    @property
    def errors(self) -> tuple[LintIssue, ...]:
        return tuple(item for item in self.issues if item.severity == "error")

    @property
    def warnings(self) -> tuple[LintIssue, ...]:
        return tuple(item for item in self.issues if item.severity == "warning")

    @property
    def has_errors(self) -> bool:
        return any(item.severity == "error" for item in self.issues)

    @property
    def ok(self) -> bool:
        return not self.has_errors


def _normalize_term(value: str) -> str:
    return " ".join(value.strip().split()).casefold()


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _check_nonstandard_unit(
    asset_type: AssetType,
    asset_key: str,
    asset_label: str,
    unit: str | None,
    issues: list[LintIssue],
) -> None:
    if unit is None:
        return
    cleaned = unit.strip()
    if not cleaned:
        return
    suggestion = _NONSTANDARD_UNIT_SUGGESTIONS.get(cleaned)
    if suggestion is not None:
        issues.append(
            LintIssue(
                severity="warning",
                category="privacy_and_unit",
                code="nonstandard_unit_label",
                asset_type=asset_type,
                asset_key=asset_key,
                message=(
                    f"{asset_label} {asset_key} 的 unit='{cleaned}' 不是国际标准码，"
                    f"无法自动套用货币/百分比/千分位格式，建议改为 {suggestion}"
                ),
            )
        )
    elif _has_cjk(cleaned):
        issues.append(
            LintIssue(
                severity="warning",
                category="privacy_and_unit",
                code="nonstandard_unit_label",
                asset_type=asset_type,
                asset_key=asset_key,
                message=(
                    f"{asset_label} {asset_key} 的 unit='{cleaned}' 含中文字符，"
                    "建议改用英文国际标准码（如 USD / CNY / % / ratio_0_1 / count / multiplier）"
                ),
            )
        )


def _split_table_ref(table_ref: str) -> tuple[str | None, str]:
    table_fqn = table_ref.split(":", 1)[1].casefold()
    if "." in table_fqn:
        db_full, short = table_fqn.rsplit(".", 1)
        return db_full, short
    return None, table_fqn


def _check_safe_ast(root: exp.Expression) -> None:
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_SQL_NODES):
            raise ValueError(f"forbidden SQL construct: {type(node).__name__}")
        if isinstance(node, exp.Table) and isinstance(node.this, (exp.Func, exp.Anonymous)):
            raise ValueError(f"forbidden table-valued function: {node.this.sql_name()}")
        if isinstance(node, exp.Anonymous):
            fn_name = node.name.casefold()
            if fn_name in _DANGEROUS_FUNCTIONS:
                raise ValueError(f"forbidden SQL function: {fn_name}")
        elif isinstance(node, exp.Func):
            fn_name = node.sql_name().casefold()
            if fn_name in _DANGEROUS_FUNCTIONS:
                raise ValueError(f"forbidden SQL function: {fn_name}")


def parse_safe_query(sql: str) -> exp.Expression:
    """Parse and validate a single read-only SQL query using Doris dialect."""
    if has_executable_comment_or_hint(sql):
        raise ValueError("forbidden SQL executable comment or optimizer hint")
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read=_SQL_DIALECT) if stmt is not None]
    except SqlglotError as exc:
        raise ValueError(f"SQL syntax error: {exc}") from exc

    if len(statements) != 1:
        raise ValueError(f"expected single SQL statement, got {len(statements)}")
    stmt = statements[0]
    if not isinstance(stmt, _ALLOWED_QUERY_ROOTS):
        raise ValueError(f"non-query SQL statement forbidden: {type(stmt).__name__}")
    _check_safe_ast(stmt)
    return stmt


def parse_safe_expression(expr_sql: str) -> exp.Expression:
    """Parse and validate a standalone SQL expression safely wrapped in SELECT (...)."""
    if has_executable_comment_or_hint(expr_sql):
        raise ValueError("forbidden SQL executable comment or optimizer hint")
    wrapped = f"SELECT (\n{expr_sql}\n)"
    try:
        statements = [
            stmt for stmt in sqlglot.parse(wrapped, read=_SQL_DIALECT) if stmt is not None
        ]
    except SqlglotError as exc:
        raise ValueError(f"SQL expression syntax error: {exc}") from exc

    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("SQL expression must parse as a single safe expression")
    select_stmt = statements[0]
    for clause in _DISALLOWED_EXPR_CLAUSES:
        if select_stmt.args.get(clause):
            raise ValueError(f"SQL expression must not contain clause: {clause}")
    if len(select_stmt.expressions) != 1 or not isinstance(select_stmt.expressions[0], exp.Paren):
        raise ValueError("SQL expression must not escape parenthesized wrapper")

    inner = select_stmt.expressions[0].this
    for sub in inner.walk():
        if isinstance(sub, _ALLOWED_QUERY_ROOTS):
            raise ValueError(f"SQL expression must not contain subquery: {type(sub).__name__}")
        if isinstance(sub, exp.Placeholder):
            raise ValueError("SQL expression must not contain parameter placeholder")
    _check_safe_ast(inner)
    return inner


def extract_single_table_columns(node: exp.Expression, table_ref: str) -> set[str]:
    """Extract column names attributable to table_ref in a single-table expression.

    Because parse_safe_expression forbids subqueries, unqualified and alias-qualified
    columns (e.g. ``phone`` or ``t.phone``) conservatively map to ``table_ref``
    (Fail-Closed). Explicitly db/catalog-qualified columns (e.g. ``other_db.tbl.phone``)
    are excluded when they do not match ``table_ref``.
    """
    target_db_full, target_short = _split_table_ref(table_ref)
    found: set[str] = set()
    for col in node.find_all(exp.Column):
        if not col.name:
            continue
        db_parts = [part.casefold() for part in (col.catalog, col.db) if part]
        if db_parts:
            col_db_full = ".".join(db_parts)
            col_table = col.table.casefold()
            if col_db_full != target_db_full or col_table != target_short:
                continue
        found.add(col.name.casefold())
    return found


def extract_table_refs(sql: str) -> list[tuple[str | None, str]]:
    """Best-effort extract non-CTE (catalog_and_db_or_none, table_name) pairs from a SQL query."""
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read=_SQL_DIALECT) if stmt is not None]
    except SqlglotError:
        return []

    refs: list[tuple[str | None, str]] = []
    for stmt in statements:
        cte_names = {cte.alias_or_name.casefold() for cte in stmt.find_all(exp.CTE)}
        for table in stmt.find_all(exp.Table):
            name = table.name.casefold()
            if not name:
                continue
            db_parts = [part.casefold() for part in (table.catalog, table.db) if part]
            db = ".".join(db_parts) or None
            if db is None and name in cte_names:
                continue
            refs.append((db, name))
    return refs


def _check_term_collisions(
    scope_label: str,
    entries: Sequence[tuple[AssetType, str, str, Sequence[str]]],
    issues: list[LintIssue],
) -> None:
    seen: dict[str, tuple[AssetType, str]] = {}
    for asset_type, asset_key, primary_name, synonyms in entries:
        terms: list[str] = [primary_name]
        for syn in synonyms:
            if not syn.strip():
                issues.append(
                    LintIssue(
                        severity="error",
                        category="synonym_conflict",
                        code="blank_synonym",
                        asset_type=asset_type,
                        asset_key=asset_key,
                        message=f"资产 {asset_key} 包含空白同义词",
                    )
                )
            else:
                terms.append(syn)

        seen_in_self: set[str] = set()
        for raw_term in terms:
            norm = _normalize_term(raw_term)
            if not norm or norm in seen_in_self:
                continue
            seen_in_self.add(norm)
            owner = seen.get(norm)
            if owner is not None and owner != (asset_type, asset_key):
                issues.append(
                    LintIssue(
                        severity="error",
                        category="synonym_conflict",
                        code="synonym_collision",
                        asset_type=asset_type,
                        asset_key=asset_key,
                        message=(
                            f"{scope_label}名称或同义词冲突: '{norm}' 同时属于 "
                            f"{owner[1]} 与 {asset_key}"
                        ),
                    )
                )
            else:
                seen[norm] = (asset_type, asset_key)


def _detect_metric_cycles(
    composite_metrics: Sequence[CompositeMetricAsset],
    issues: list[LintIssue],
) -> None:
    deps_by_code: dict[str, list[str]] = {
        m.code: list(m.depends_on_metrics) for m in composite_metrics
    }
    metric_by_code = {m.code: m for m in composite_metrics}
    color: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    reported_cycles: set[tuple[str, ...]] = set()

    def dfs(code: str, stack: list[str]) -> None:
        color[code] = 1
        stack.append(code)
        for dep in deps_by_code.get(code, ()):
            if dep == code:
                cycle_key = (code,)
                if cycle_key not in reported_cycles:
                    reported_cycles.add(cycle_key)
                    metric = metric_by_code[code]
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="metric_cycle",
                            asset_type=AssetType.METRIC,
                            asset_key=compute_asset_key(metric),
                            message=f"复合指标循环依赖: {code} -> {code}",
                        )
                    )
                continue
            if dep not in deps_by_code:
                continue
            state = color.get(dep, 0)
            if state == 1:
                start = stack.index(dep)
                cycle_path = [*stack[start:], dep]
                canonical = tuple(sorted(stack[start:]))
                if canonical not in reported_cycles:
                    reported_cycles.add(canonical)
                    metric = metric_by_code[code]
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="metric_cycle",
                            asset_type=AssetType.METRIC,
                            asset_key=compute_asset_key(metric),
                            message=f"复合指标循环依赖: {' -> '.join(cycle_path)}",
                        )
                    )
            elif state == 0:
                dfs(dep, stack)
        stack.pop()
        color[code] = 2

    for code in sorted(deps_by_code):
        if color.get(code, 0) == 0:
            dfs(code, [])


def lint_domain_records(domain_code: str, records: Sequence[AssetRecord]) -> LintReport:
    """Run all 4 static lint checks against a module's candidate edit-area records."""
    issues: list[LintIssue] = []

    domain_rec = next(
        (
            rec
            for rec in records
            if isinstance(rec.asset, DomainAsset) and rec.asset.code == domain_code
        ),
        None,
    )
    if domain_rec is None:
        issues.append(
            LintIssue(
                severity="error",
                category="reference",
                code="missing_domain",
                asset_type=AssetType.DOMAIN,
                asset_key=domain_code,
                message=f"missing domain: {domain_code}",
            )
        )
        return LintReport(domain_code=domain_code, issues=tuple(issues))
    if domain_rec.status != "active":
        issues.append(
            LintIssue(
                severity="error",
                category="reference",
                code="disabled_domain",
                asset_type=AssetType.DOMAIN,
                asset_key=domain_code,
                message=f"disabled domain: {domain_code}",
            )
        )
        return LintReport(domain_code=domain_code, issues=tuple(issues))

    domain = domain_rec.asset
    assert isinstance(domain, DomainAsset)

    table_rec_by_ref = {
        rec.asset.table_ref: rec for rec in records if isinstance(rec.asset, TableAsset)
    }
    for ref in domain.table_refs:
        rec = table_rec_by_ref.get(ref)
        if rec is None:
            issues.append(
                LintIssue(
                    severity="error",
                    category="reference",
                    code="missing_table",
                    asset_type=AssetType.DOMAIN,
                    asset_key=domain_code,
                    message=f"missing table: {ref}",
                )
            )
        elif rec.status != "active":
            issues.append(
                LintIssue(
                    severity="error",
                    category="reference",
                    code="disabled_table",
                    asset_type=AssetType.DOMAIN,
                    asset_key=domain_code,
                    message=f"disabled table: {ref}",
                )
            )

    bound_refs = set(domain.table_refs)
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

    # Index active columns, privacy columns, and active metrics.
    active_cols_by_table: dict[str, set[str]] = defaultdict(set)
    restricted_cols_by_table: dict[str, set[str]] = defaultdict(set)
    cols_by_table: dict[str, list[ColumnAsset]] = defaultdict(list)
    for col in columns:
        active_cols_by_table[col.table_ref].add(col.column_name)
        cols_by_table[col.table_ref].append(col)
        if col.privacy in _RESTRICTED_PRIVACY:
            restricted_cols_by_table[col.table_ref].add(col.column_name.casefold())

    active_metric_codes = {m.code for m in metrics}
    active_table_refs = {t.table_ref for t in tables}

    def _validate_sql_expr(
        asset_type: AssetType,
        asset_key: str,
        field_name: str,
        raw_sql: str | None,
    ) -> exp.Expression | None:
        if raw_sql is None or not raw_sql.strip():
            return None
        try:
            return parse_safe_expression(raw_sql)
        except ValueError as exc:
            issues.append(
                LintIssue(
                    severity="error",
                    category="sql_safety",
                    code="unsafe_sql_expression",
                    asset_type=asset_type,
                    asset_key=asset_key,
                    message=f"{asset_key}.{field_name} SQL 校验失败: {exc}",
                )
            )
            return None

    def _validate_sql_query(
        asset_type: AssetType,
        asset_key: str,
        field_name: str,
        raw_sql: str | None,
    ) -> exp.Expression | None:
        if raw_sql is None or not raw_sql.strip():
            return None
        try:
            return parse_safe_query(raw_sql)
        except ValueError as exc:
            issues.append(
                LintIssue(
                    severity="error",
                    category="sql_safety",
                    code="unsafe_sql_query",
                    asset_type=asset_type,
                    asset_key=asset_key,
                    message=f"{asset_key}.{field_name} SQL 校验失败: {exc}",
                )
            )
            return None

    def _check_privacy_refs(
        asset_type: AssetType,
        asset_key: str,
        field_name: str,
        table_ref: str,
        node: exp.Expression | None,
    ) -> None:
        if node is None:
            return
        restricted = restricted_cols_by_table.get(table_ref)
        if not restricted:
            return
        hit = sorted(extract_single_table_columns(node, table_ref) & restricted)
        for col_name in hit:
            issues.append(
                LintIssue(
                    severity="error",
                    category="privacy_and_unit",
                    code="privacy_column_referenced",
                    asset_type=asset_type,
                    asset_key=asset_key,
                    message=(f"{asset_key}.{field_name} 引用了受限隐私列 {table_ref}.{col_name}"),
                )
            )

    # 1, 3, 4 checks for tables
    for table in tables:
        t_ref = table.table_ref
        if table.partition_column and table.partition_column.strip():
            pcol = table.partition_column.strip()
            if pcol not in active_cols_by_table.get(t_ref, set()):
                issues.append(
                    LintIssue(
                        severity="error",
                        category="reference",
                        code="missing_partition_column",
                        asset_type=AssetType.TABLE,
                        asset_key=t_ref,
                        message=f"表 {t_ref} 的 partition_column '{pcol}' 未在启用的字段中登记",
                    )
                )
        elif table.category == "business":
            issues.append(
                LintIssue(
                    severity="warning",
                    category="privacy_and_unit",
                    code="missing_partition_column_warning",
                    asset_type=AssetType.TABLE,
                    asset_key=t_ref,
                    message=f"业务表 {t_ref} 未配置 partition_column",
                )
            )
        _validate_sql_query(AssetType.TABLE, t_ref, "view_sql", table.view_sql)
        default_filter_ast = _validate_sql_expr(
            AssetType.TABLE, t_ref, "default_filter", table.default_filter
        )
        _check_privacy_refs(AssetType.TABLE, t_ref, "default_filter", t_ref, default_filter_ast)

    # Unit warnings for columns
    for col in columns:
        col_key = compute_asset_key(col)
        if col.conversion_hint and col.conversion_hint.strip():
            if col.unit is None or not col.unit.strip():
                issues.append(
                    LintIssue(
                        severity="warning",
                        category="privacy_and_unit",
                        code="missing_column_unit",
                        asset_type=AssetType.COLUMN,
                        asset_key=col_key,
                        message=f"字段 {col_key} 配置了 conversion_hint 但未填写 unit",
                    )
                )
        _check_nonstandard_unit(AssetType.COLUMN, col_key, "字段", col.unit, issues)

    # Reference & privacy checks for value anchors
    for va in value_anchors:
        va_key = compute_asset_key(va)
        if va.column_name not in active_cols_by_table.get(va.table_ref, set()):
            issues.append(
                LintIssue(
                    severity="error",
                    category="reference",
                    code="missing_value_anchor_column",
                    asset_type=AssetType.VALUE_ANCHOR,
                    asset_key=va_key,
                    message=(
                        f"编码翻译 {va_key} 引用的列 {va.table_ref}.{va.column_name} 未启用或不存在"
                    ),
                )
            )
        if va.column_name.casefold() in restricted_cols_by_table.get(va.table_ref, set()):
            issues.append(
                LintIssue(
                    severity="error",
                    category="privacy_and_unit",
                    code="privacy_value_anchor",
                    asset_type=AssetType.VALUE_ANCHOR,
                    asset_key=va_key,
                    message=(
                        f"受限隐私列 {va.table_ref}.{va.column_name} 严禁配置编码翻译 {va_key}"
                    ),
                )
            )

    # Reference & SQL checks for joins
    for join in joins:
        j_key = compute_asset_key(join)
        left_cols = active_cols_by_table.get(join.left_table_ref, set())
        right_cols = active_cols_by_table.get(join.right_table_ref, set())
        for cond in join.on:
            if cond.left_column not in left_cols:
                issues.append(
                    LintIssue(
                        severity="error",
                        category="reference",
                        code="missing_join_column",
                        asset_type=AssetType.JOIN,
                        asset_key=j_key,
                        message=(
                            f"关联边 {j_key} 左列 {join.left_table_ref}.{cond.left_column} "
                            "未启用或不存在"
                        ),
                    )
                )
            if cond.right_column not in right_cols:
                issues.append(
                    LintIssue(
                        severity="error",
                        category="reference",
                        code="missing_join_column",
                        asset_type=AssetType.JOIN,
                        asset_key=j_key,
                        message=(
                            f"关联边 {j_key} 右列 {join.right_table_ref}.{cond.right_column} "
                            "未启用或不存在"
                        ),
                    )
                )
        _validate_sql_expr(AssetType.JOIN, j_key, "extra_condition", join.extra_condition)

    # Metrics checks
    composite_metrics: list[CompositeMetricAsset] = []
    for metric in metrics:
        m_key = compute_asset_key(metric)
        if metric.unit is None or not metric.unit.strip():
            issues.append(
                LintIssue(
                    severity="warning",
                    category="privacy_and_unit",
                    code="missing_metric_unit",
                    asset_type=AssetType.METRIC,
                    asset_key=m_key,
                    message=f"指标 {m_key} 未填写 unit",
                )
            )
        else:
            _check_nonstandard_unit(AssetType.METRIC, m_key, "指标", metric.unit, issues)
        if isinstance(metric, SingleMetricAsset):
            seen_route_tables: set[str] = set()
            for idx, route in enumerate(metric.routes):
                if route.table_ref in seen_route_tables:
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="duplicate_metric_route",
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            message=f"单表指标 {m_key} 存在重复路由表: {route.table_ref}",
                        )
                    )
                seen_route_tables.add(route.table_ref)
                if route.table_ref not in bound_refs:
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="route_table_out_of_domain",
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            message=(
                                f"指标 {m_key} 路由表 {route.table_ref} 未绑定到模块 {domain_code}"
                            ),
                        )
                    )
                elif route.table_ref in active_table_refs:
                    table_cols = active_cols_by_table.get(route.table_ref, set())
                    for dim in route.dimensions:
                        if dim not in table_cols:
                            issues.append(
                                LintIssue(
                                    severity="error",
                                    category="reference",
                                    code="missing_route_dimension",
                                    asset_type=AssetType.METRIC,
                                    asset_key=m_key,
                                    message=(
                                        f"指标 {m_key} 维度列 {route.table_ref}.{dim} "
                                        "未启用或不存在"
                                    ),
                                )
                            )
                expr_ast = _validate_sql_expr(
                    AssetType.METRIC, m_key, f"routes[{idx}].expression", route.expression
                )
                filter_ast = _validate_sql_expr(
                    AssetType.METRIC, m_key, f"routes[{idx}].filter", route.filter
                )
                _check_privacy_refs(
                    AssetType.METRIC, m_key, f"routes[{idx}].expression", route.table_ref, expr_ast
                )
                _check_privacy_refs(
                    AssetType.METRIC, m_key, f"routes[{idx}].filter", route.table_ref, filter_ast
                )
        else:
            composite_metrics.append(metric)
            for ref in metric.depends_on_tables:
                if ref not in bound_refs:
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="metric_table_out_of_domain",
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            message=f"复合指标 {m_key} 依赖表 {ref} 未绑定到模块 {domain_code}",
                        )
                    )
            for dep_code in metric.depends_on_metrics:
                if dep_code not in active_metric_codes:
                    issues.append(
                        LintIssue(
                            severity="error",
                            category="reference",
                            code="missing_metric_dependency",
                            asset_type=AssetType.METRIC,
                            asset_key=m_key,
                            message=(
                                f"复合指标 {m_key} 依赖子指标 '{dep_code}' 在模块 {domain_code} "
                                "中不存在或已停用"
                            ),
                        )
                    )
            _validate_sql_query(AssetType.METRIC, m_key, "reference_sql", metric.reference_sql)

    _detect_metric_cycles(composite_metrics, issues)

    # Rules checks
    for rule in rules:
        r_key = compute_asset_key(rule)
        for ref in rule.bound_table_refs:
            if ref not in bound_refs:
                issues.append(
                    LintIssue(
                        severity="error",
                        category="reference",
                        code="rule_table_out_of_domain",
                        asset_type=AssetType.RULE,
                        asset_key=r_key,
                        message=f"规则 {r_key} 绑定表 {ref} 未绑定到模块 {domain_code}",
                    )
                )
        for m_code in rule.bound_metric_codes:
            if m_code not in active_metric_codes:
                issues.append(
                    LintIssue(
                        severity="error",
                        category="reference",
                        code="missing_rule_metric",
                        asset_type=AssetType.RULE,
                        asset_key=r_key,
                        message=(
                            f"规则 {r_key} 绑定指标 '{m_code}' 在模块 {domain_code} "
                            "中不存在或已停用"
                        ),
                    )
                )
        _validate_sql_expr(AssetType.RULE, r_key, "sql_condition", rule.sql_condition)

    # Verified query SQL checks
    bound_fqns = {_split_table_ref(ref) for ref in bound_refs}
    bound_shorts = {short for _, short in bound_fqns}
    for vq in verified_queries:
        vq_key = compute_asset_key(vq)
        if _validate_sql_query(AssetType.VERIFIED_QUERY, vq_key, "sql", vq.sql) is None:
            continue
        seen_unbound: set[str] = set()
        for sql_db, sql_tbl in extract_table_refs(vq.sql):
            is_bound = (
                sql_tbl in bound_shorts if sql_db is None else (sql_db, sql_tbl) in bound_fqns
            )
            if is_bound:
                continue
            tbl_label = f"{sql_db}.{sql_tbl}" if sql_db else sql_tbl
            if tbl_label in seen_unbound:
                continue
            seen_unbound.add(tbl_label)
            issues.append(
                LintIssue(
                    severity="warning",
                    category="reference",
                    code="verified_query_table_out_of_domain",
                    asset_type=AssetType.VERIFIED_QUERY,
                    asset_key=vq_key,
                    message=(
                        f"黄金案例 {vq_key} 的 SQL 引用了未绑定到模块 {domain_code} 的表 "
                        f"'{tbl_label}'"
                    ),
                )
            )

    # 2. Name & synonym collision checks within each scope
    _check_term_collisions(
        f"模块 {domain_code} 绑定表",
        [(AssetType.TABLE, t.table_ref, t.name, t.synonyms) for t in tables],
        issues,
    )
    for t_ref, t_cols in sorted(cols_by_table.items()):
        _check_term_collisions(
            f"表 {t_ref} 字段",
            [(AssetType.COLUMN, compute_asset_key(c), c.name, c.synonyms) for c in t_cols],
            issues,
        )
    va_by_col: dict[tuple[str, str], list[ValueAnchorAsset]] = defaultdict(list)
    for va in value_anchors:
        va_by_col[(va.table_ref, va.column_name)].append(va)
    for (t_ref, col_name), vas in sorted(va_by_col.items()):
        _check_term_collisions(
            f"列 {t_ref}.{col_name} 编码翻译",
            [(AssetType.VALUE_ANCHOR, compute_asset_key(v), v.label, v.synonyms) for v in vas],
            issues,
        )
    _check_term_collisions(
        f"模块 {domain_code} 指标",
        [(AssetType.METRIC, compute_asset_key(m), m.name, m.synonyms) for m in metrics],
        issues,
    )
    _check_term_collisions(
        f"模块 {domain_code} 规则",
        [(AssetType.RULE, compute_asset_key(r), r.name, r.synonyms) for r in rules],
        issues,
    )

    return LintReport(domain_code=domain_code, issues=tuple(issues))
