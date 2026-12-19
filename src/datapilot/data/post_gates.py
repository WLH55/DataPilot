"""Post-execution gates: dual output, anti-NULL cheat, 0-row probes, and 0-token grounding."""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import traverse_scope

from datapilot.core.contracts import DataObjectMeta
from datapilot.core.errors import RecoverableToolError
from datapilot.data.storage import ParquetStore

_SIMPLE_PREDICATE_TYPES = (
    exp.EQ,
    exp.NEQ,
    exp.In,
    exp.Between,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.ILike,
    exp.Is,
)

_B_L = r"(?<![A-Za-z0-9_])"
_B_R = r"(?![A-Za-z0-9_])"

_NON_METRIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?m)^[ \t]*(?:#{1,6}[ \t]+)?"
        r"(?:\d{1,2}[.\)][ \t]+|\(\d{1,2}\)[ \t]*|（\d{1,2}）[ \t]*|\d{1,2}[）、][ \t]*)"
    ),
    re.compile(
        rf"{_B_L}\d{{4}}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])"
        rf"(?:[T ]\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?{_B_R}"
    ),
    re.compile(rf"{_B_L}\d{{4}}[-/](?:0?[1-9]|1[0-2]){_B_R}"),
    re.compile(rf"{_B_L}\d{{1,2}}:\d{{2}}(?::\d{{2}})?{_B_R}"),
    re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]"),
    re.compile(r"(?:近|最近|过去)\s*\d+\s*(?:天|日|周|个月|月|年)"),
    re.compile(
        rf"{_B_L}(?:last|past)\s+\d+\s+(?:days?|weeks?|months?|years?){_B_R}", re.IGNORECASE
    ),
    re.compile(rf"{_B_L}v\d+(?:\.\d+)*{_B_R}", re.IGNORECASE),
    re.compile(
        rf"(?:{_B_L}(?:version|ver\.?){_B_R}|版本)\s*[:：=]?\s*\d+(?:\.\d+)*{_B_R}", re.IGNORECASE
    ),
    re.compile(rf"{_B_L}\d+(?:\.\d+){{2,}}{_B_R}"),
    re.compile(rf"{_B_L}[A-Za-z0-9_]+_id\s*(?:=|:|：|为|是|\s)\s*\d+{_B_R}", re.IGNORECASE),
    re.compile(
        rf"(?:{_B_L}id\s*(?:=|:|：|为|是)\s*\d+{_B_R}|(?:编号|项目\s*ID|用户\s*ID|活动\s*ID)\s*(?:=|:|：|为|是)?\s*\d+{_B_R})",
        re.IGNORECASE,
    ),
    re.compile(rf"{_B_L}#\d+{_B_R}"),
    re.compile(rf"{_B_L}(?:top|rank|no\.?)\s*\d+{_B_R}", re.IGNORECASE),
    re.compile(r"(?:前\s*\d+(?!\s*%)\s*(?:名|个|位|项|条|大)|第\s*\d+\s*(?:名|个|位|项|条|梯队)?)"),
    re.compile(rf"{_B_L}D(?:[0-9]|[12][0-9]|30){_B_R}", re.IGNORECASE),
    re.compile(rf"{_B_L}T[+-]\d+{_B_R}", re.IGNORECASE),
    re.compile(rf"{_B_L}(?:UTC|GMT)[+-]\d{{1,2}}{_B_R}", re.IGNORECASE),
    re.compile(rf"(?:数据对象|{_B_L}obj_id)\s*[:：=]\s*[A-Za-z0-9_-]+{_B_R}", re.IGNORECASE),
    re.compile(rf"{_B_L}[A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]*{_B_R}"),
)

_CURRENCY_SUFFIXES = r"USD|CNY|RMB|EUR|GBP|JPY|HKD|SGD"
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:"
    r"(?P<currency_pre>[$¥￥€])(?P<sign_post>[+-])"
    r"|(?P<sign_pre>(?<![\d%])[+-])?(?P<currency>[$¥￥€])"
    r"|(?P<sign_only>(?<![\d%])[+-])"
    r")?"
    r"(?P<digits>\d{1,3}(?:,\d{3})+|\d+)"
    r"(?:\.(?P<frac>\d+))?"
    rf"(?P<scale>万|亿|[KkMmBb](?=(?:{_CURRENCY_SUFFIXES})?(?!(?:\.\d|[A-Za-z0-9_]))))?"
    rf"(?P<suffix>%|pp|pct|{_CURRENCY_SUFFIXES})?"
    r"(?!(?:\.\d|[A-Za-z0-9_]))",
    re.IGNORECASE,
)

_PERCENT_SUFFIXES = frozenset({"%", "pp", "pct"})

_UNIT_MULTIPLIERS: dict[str, float] = {
    "万": 1e4,
    "亿": 1e8,
    "K": 1e3,
    "M": 1e6,
    "B": 1e9,
}
_PAIRWISE_CAP = 100
_TRUNCATION_SUFFIX = "\n... [truncated]"


@dataclass(frozen=True, slots=True)
class DualOutputPreview:
    obj_id: str
    total_rows: int
    shown_rows: int
    truncated_rows: bool
    truncated_chars: bool
    columns: tuple[str, ...]
    rows: list[dict[str, Any]]
    rendered_text: str


@dataclass(frozen=True, slots=True)
class ZeroRowProbeSpec:
    predicate_sql: str
    probe_sql: str


@dataclass(frozen=True, slots=True)
class ZeroRowProbeResult:
    predicate_sql: str
    matched: bool


@dataclass(frozen=True, slots=True)
class NumberEvidence:
    raw_token: str
    value: float
    source: str


@dataclass(frozen=True, slots=True)
class NumberGroundingReport:
    passed: bool
    matched: tuple[NumberEvidence, ...]
    ungrounded_numbers: tuple[float, ...]
    ungrounded_tokens: tuple[str, ...]


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    if max_chars <= 3:
        return text[:max_chars], True
    return f"{text[: max_chars - 3]}...", True


def _format_cell(value: Any) -> str:
    if value is None:
        return "NULL"
    return str(value).replace("\r", " ").replace("\n", " ")


def build_dual_output(
    meta: DataObjectMeta,
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int = 40,
    max_cell_chars: int = 200,
    max_total_chars: int = 8000,
    pii_columns: frozenset[str] = frozenset(),
) -> DualOutputPreview:
    if max_rows < 0 or max_cell_chars < 1 or max_total_chars < 1:
        raise ValueError("Preview limits must be valid positive bounds (max_rows >= 0).")
    columns = tuple(col.name for col in meta.columns)
    pii_lower = {col.strip().lower() for col in pii_columns}
    total_rows = max(meta.row_count, len(rows))
    truncated_chars = False
    sanitized_rows: list[dict[str, Any]] = []
    for raw_row in rows[:max_rows]:
        clean_row: dict[str, Any] = {}
        for col in columns:
            val = raw_row.get(col)
            if col.lower() in pii_lower:
                clean_row[col] = None if val is None else "***"
            elif isinstance(val, str):
                clipped, was_clipped = _truncate_text(val, max_cell_chars)
                clean_row[col] = clipped
                truncated_chars = truncated_chars or was_clipped
            elif val is not None and len(str(val)) > max_cell_chars:
                clipped, _ = _truncate_text(str(val), max_cell_chars)
                clean_row[col] = clipped
                truncated_chars = True
            else:
                clean_row[col] = val
        sanitized_rows.append(clean_row)

    header_lines = [
        f"obj_id={meta.obj_id} total_rows={total_rows}",
        " | ".join(columns),
    ]
    lines = list(header_lines)
    current_len = sum(len(line) for line in lines) + len(lines) - 1
    kept_rows: list[dict[str, Any]] = []
    char_budget_hit = False
    for idx, row in enumerate(sanitized_rows):
        row_line = " | ".join(_format_cell(row[col]) for col in columns)
        more_after = idx + 1 < len(sanitized_rows) or len(sanitized_rows) < total_rows
        reserve = len(_TRUNCATION_SUFFIX) if more_after else 0
        if current_len + 1 + len(row_line) + reserve > max_total_chars:
            char_budget_hit = True
            truncated_chars = True
            break
        lines.append(row_line)
        kept_rows.append(row)
        current_len += 1 + len(row_line)

    truncated_rows = len(kept_rows) < total_rows
    rendered = "\n".join(lines)
    if (char_budget_hit or truncated_rows) and len(rendered) + len(_TRUNCATION_SUFFIX) <= (
        max_total_chars
    ):
        rendered += _TRUNCATION_SUFFIX
    elif len(rendered) > max_total_chars:
        rendered, _ = _truncate_text(rendered, max_total_chars)
        truncated_chars = True

    return DualOutputPreview(
        obj_id=meta.obj_id,
        total_rows=total_rows,
        shown_rows=len(kept_rows),
        truncated_rows=truncated_rows,
        truncated_chars=truncated_chars,
        columns=columns,
        rows=kept_rows,
        rendered_text=rendered,
    )


def check_select_null_cheat(sql: str, dialect: str, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    if not all(value is None for row in rows for value in row.values()):
        return
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except ParseError:
        return
    has_table = any(
        isinstance(src, exp.Table) and src.name.lower() != "dual"
        for scope in traverse_scope(tree)
        for src in scope.sources.values()
    )
    if not has_table:
        raise RecoverableToolError(
            "SELECT_NULL_CHEAT",
            "Query returned only NULL values without querying any real table source.",
        )


def _unwrap_source_table(
    node: exp.Expr | None, cte_names: frozenset[str]
) -> tuple[str, exp.Table] | None:
    if isinstance(node, exp.Table):
        if not node.db and not node.catalog and node.name.lower() in cte_names:
            return None
        tbl = node.copy()
        tbl.set("laterals", None)
        return (tbl.alias_or_name or tbl.name).lower(), tbl
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
        inner = node.this
        if inner.args.get("joins"):
            return None
        inner_from = inner.args.get("from_")
        inner_this = inner_from.this if isinstance(inner_from, exp.From) else None
        unwrapped = _unwrap_source_table(inner_this, cte_names)
        if unwrapped is None:
            return None
        _, tbl = unwrapped
        outer_alias = node.alias
        if outer_alias and outer_alias.lower() != tbl.name.lower():
            tbl.set("alias", exp.TableAlias(this=exp.to_identifier(outer_alias)))
        return (outer_alias or tbl.alias_or_name or tbl.name).lower(), tbl
    return None


def _flatten_top_and(expr: exp.Expr) -> list[exp.Expr]:
    node = expr
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return [*_flatten_top_and(node.left), *_flatten_top_and(node.right)]
    return [node]


def _combine_and(preds: Sequence[exp.Expr]) -> exp.Expr:
    combined = preds[0].copy()
    for pred in preds[1:]:
        combined = exp.and_(combined, pred.copy())
    return combined


def build_zero_row_probes(
    sql: str,
    dialect: str,
    *,
    max_probes: int = 3,
    preserve_columns: frozenset[str] = frozenset(),
) -> list[ZeroRowProbeSpec]:
    if max_probes <= 0:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except ParseError:
        return []
    if not isinstance(tree, exp.Select):
        return []
    where = tree.args.get("where")
    if not isinstance(where, exp.Where) or where.this is None:
        return []

    with_clause = tree.args.get("with_")
    cte_names = frozenset(
        cte.alias_or_name.lower()
        for cte in (with_clause.expressions if isinstance(with_clause, exp.With) else ())
        if cte.alias_or_name
    )
    source_tables: dict[str, exp.Table] = {}
    from_clause = tree.args.get("from_")
    if isinstance(from_clause, exp.From):
        extracted = _unwrap_source_table(from_clause.this, cte_names)
        if extracted is not None:
            source_tables[extracted[0]] = extracted[1]
    for join in tree.args.get("joins") or ():
        extracted = _unwrap_source_table(join.this, cte_names)
        if extracted is not None:
            source_tables[extracted[0]] = extracted[1]
    if not source_tables:
        return []

    preserve_lower = frozenset(col.strip().lower() for col in preserve_columns if col.strip())
    items: list[tuple[str, exp.Table, str, exp.Expr, str]] = []
    seen_preds: set[str] = set()
    for pred in _flatten_top_and(where.this):
        if not isinstance(pred, _SIMPLE_PREDICATE_TYPES):
            continue
        if pred.find(exp.Select) is not None or pred.find(exp.Subquery) is not None:
            continue
        cols = list(pred.find_all(exp.Column))
        if len(cols) != 1:
            continue
        col = cols[0]
        if col.table:
            target_key = col.table.lower()
            target = source_tables.get(target_key)
        elif len(source_tables) == 1:
            target_key, target = next(iter(source_tables.items()))
        else:
            target_key, target = "", None
        if target is None:
            continue
        predicate_sql = pred.sql(dialect=dialect)
        if predicate_sql in seen_preds:
            continue
        seen_preds.add(predicate_sql)
        items.append((target_key, target, col.name.lower(), pred, predicate_sql))

    preserved_by_table: dict[str, list[tuple[str, exp.Expr]]] = {}
    if preserve_lower:
        for target_key, _, col_lower, pred, _ in items:
            if col_lower in preserve_lower:
                preserved_by_table.setdefault(target_key, []).append((col_lower, pred))

    specs: list[ZeroRowProbeSpec] = []
    emitted_preserved: set[tuple[str, str]] = set()
    for target_key, target, col_lower, pred, predicate_sql in items:
        table_preserved = preserved_by_table.get(target_key, ())
        if col_lower in preserve_lower:
            group_key = (target_key, col_lower)
            if group_key in emitted_preserved:
                continue
            emitted_preserved.add(group_key)
            col_preds = [p for c, p in table_preserved if c == col_lower]
            other_preserved = [p for c, p in table_preserved if c != col_lower]
            probe_where = _combine_and([*col_preds, *other_preserved])
            label_sql = _combine_and(col_preds).sql(dialect=dialect)
        else:
            probe_where = _combine_and([pred, *(p for _, p in table_preserved)])
            label_sql = predicate_sql
        probe_sql = (
            exp.select(exp.Literal.number(1))
            .from_(target.copy())
            .where(probe_where)
            .limit(1)
            .sql(dialect=dialect)
        )
        specs.append(ZeroRowProbeSpec(predicate_sql=label_sql, probe_sql=probe_sql))
        if len(specs) >= max_probes:
            break
    return specs


@dataclass(frozen=True, slots=True)
class _ExtractedNumber:
    raw_token: str
    value: float
    is_percent: bool


def _mask_non_metric_spans(text: str) -> str:
    masked = text
    for pattern in _NON_METRIC_PATTERNS:
        masked = pattern.sub(lambda match: " " * len(match.group(0)), masked)
    return masked


def _extract_candidate_numbers(answer_text: str) -> list[_ExtractedNumber]:
    masked = _mask_non_metric_spans(answer_text)
    extracted: list[_ExtractedNumber] = []
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        sign = match.group("sign_post") or match.group("sign_pre") or match.group("sign_only") or ""
        digits = match.group("digits").replace(",", "")
        frac = match.group("frac")
        scale = match.group("scale") or ""
        suffix = (match.group("suffix") or "").lower()
        raw_num = float(f"{sign}{digits}.{frac}" if frac else f"{sign}{digits}")
        if not math.isfinite(raw_num):
            continue
        is_percent = suffix in _PERCENT_SUFFIXES
        scale_key = scale.upper() if scale.isascii() else scale
        if scale_key in _UNIT_MULTIPLIERS:
            raw_num *= _UNIT_MULTIPLIERS[scale_key]
        extracted.append(
            _ExtractedNumber(raw_token=match.group(0), value=raw_num, is_percent=is_percent)
        )
    return extracted


class _IndexedPool:
    """Sorted numeric pool supporting fast tolerance-based grounding lookup."""

    def __init__(self, entries: Sequence[tuple[float, str]]) -> None:
        deduped: dict[float, str] = {}
        for value, source in entries:
            if math.isfinite(value) and value not in deduped:
                deduped[value] = source
        ordered = sorted(deduped.items(), key=lambda item: item[0])
        self._values = [item[0] for item in ordered]
        self._sources = [item[1] for item in ordered]

    def find_match(self, target: float, *, abs_tol: float, rel_tol: float) -> str | None:
        if not self._values:
            return None
        if rel_tol < 1.0:
            margin = max(abs_tol, rel_tol * abs(target) / (1.0 - rel_tol)) + 1e-12
            lo = bisect.bisect_left(self._values, target - margin)
            hi = bisect.bisect_right(self._values, target + margin)
        else:
            lo, hi = 0, len(self._values)
        best_source: str | None = None
        best_diff = math.inf
        for idx in range(lo, hi):
            candidate = self._values[idx]
            if math.isclose(target, candidate, rel_tol=rel_tol, abs_tol=abs_tol):
                diff = abs(target - candidate)
                if diff < best_diff:
                    best_diff = diff
                    best_source = self._sources[idx]
        return best_source


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        num = float(value)
        return num if math.isfinite(num) else None
    return None


def _pair_indices(values: Sequence[float]) -> list[tuple[int, int]]:
    count = len(values)
    if count < 2:
        return []
    if count <= _PAIRWISE_CAP:
        return [(i, j) for i in range(count) for j in range(i + 1, count)]
    pairs: set[tuple[int, int]] = {(i, i + 1) for i in range(count - 1)}
    min_idx = min(range(count), key=lambda idx: values[idx])
    max_idx = max(range(count), key=lambda idx: values[idx])
    anchors = sorted({0, count - 1, min_idx, max_idx})
    for a_pos in range(len(anchors)):
        for b_pos in range(a_pos + 1, len(anchors)):
            pairs.add((anchors[a_pos], anchors[b_pos]))
    return sorted(pairs)


def _build_grounding_pools(
    objects: Sequence[DataObjectMeta], store: ParquetStore
) -> tuple[_IndexedPool, _IndexedPool, _IndexedPool, _IndexedPool]:
    raw_primary: list[tuple[float, str]] = []
    raw_derived: list[tuple[float, str]] = []
    pct_primary: list[tuple[float, str]] = []
    pct_derived: list[tuple[float, str]] = []

    for meta in objects:
        table = store.read_arrow_table(meta)
        pydict = table.to_pydict()
        for col_name, col_values in pydict.items():
            nums: list[tuple[int, float]] = []
            for row_idx, cell in enumerate(col_values):
                num = _as_finite_float(cell)
                if num is not None:
                    nums.append((row_idx, num))
                    raw_primary.append((num, f"{meta.obj_id}.{col_name}[{row_idx}]"))
                    pct_primary.append((num, f"{meta.obj_id}.{col_name}[{row_idx}]"))
                    pct_primary.append((num * 100.0, f"{meta.obj_id}.{col_name}[{row_idx}]*100%"))
            if not nums:
                continue
            vals = [item[1] for item in nums]
            col_sum = math.fsum(vals)
            col_avg = col_sum / len(vals)
            raw_primary.append((col_sum, f"{meta.obj_id}.{col_name}.sum"))
            raw_primary.append((col_avg, f"{meta.obj_id}.{col_name}.avg"))
            pct_primary.append((col_sum, f"{meta.obj_id}.{col_name}.sum"))
            pct_primary.append((col_avg, f"{meta.obj_id}.{col_name}.avg"))
            pct_primary.append((col_avg * 100.0, f"{meta.obj_id}.{col_name}.avg*100%"))
            if abs(col_sum) > 1e-12:
                for row_idx, val in nums:
                    ratio = val / col_sum
                    raw_derived.append((ratio, f"{meta.obj_id}.{col_name}[{row_idx}]/sum"))
                    pct_derived.append((ratio * 100.0, f"{meta.obj_id}.{col_name}[{row_idx}]/sum%"))
            for i, j in _pair_indices(vals):
                row_i, val_i = nums[i]
                row_j, val_j = nums[j]
                delta = val_j - val_i
                src_delta = f"{meta.obj_id}.{col_name}.delta[{row_i},{row_j}]"
                raw_derived.append((delta, src_delta))
                raw_derived.append((-delta, src_delta))
                if abs(val_i) <= 1.0 and abs(val_j) <= 1.0:
                    pct_derived.append((delta * 100.0, f"{src_delta}*100pp"))
                    pct_derived.append((-delta * 100.0, f"{src_delta}*100pp"))
                if abs(val_i) > 1e-12:
                    pct = (val_j - val_i) / val_i
                    src_pct = f"{meta.obj_id}.{col_name}.pct_change[{row_i},{row_j}]"
                    raw_derived.append((pct, src_pct))
                    raw_derived.append((-pct, src_pct))
                    pct_derived.append((pct * 100.0, f"{src_pct}%"))
                    pct_derived.append((-pct * 100.0, f"{src_pct}%"))
                if abs(val_j) > 1e-12:
                    pct_rev = (val_i - val_j) / val_j
                    src_rev = f"{meta.obj_id}.{col_name}.pct_change[{row_j},{row_i}]"
                    raw_derived.append((pct_rev, src_rev))
                    raw_derived.append((-pct_rev, src_rev))
                    pct_derived.append((pct_rev * 100.0, f"{src_rev}%"))
                    pct_derived.append((-pct_rev * 100.0, f"{src_rev}%"))

    return (
        _IndexedPool(raw_primary),
        _IndexedPool(raw_derived),
        _IndexedPool(pct_primary),
        _IndexedPool(pct_derived),
    )


def verify_answer_numbers(
    answer_text: str,
    objects: Sequence[DataObjectMeta],
    store: ParquetStore,
    *,
    abs_tol: float = 0.02,
    rel_tol: float = 0.005,
) -> NumberGroundingReport:
    candidates = _extract_candidate_numbers(answer_text)
    if not candidates:
        return NumberGroundingReport(
            passed=True, matched=(), ungrounded_numbers=(), ungrounded_tokens=()
        )
    raw_primary, raw_derived, pct_primary, pct_derived = _build_grounding_pools(objects, store)
    matched: list[NumberEvidence] = []
    ungrounded_numbers: list[float] = []
    ungrounded_tokens: list[str] = []

    for cand in candidates:
        if cand.is_percent:
            source = pct_primary.find_match(
                cand.value, abs_tol=abs_tol, rel_tol=rel_tol
            ) or pct_derived.find_match(cand.value, abs_tol=abs_tol, rel_tol=rel_tol)
        else:
            source = raw_primary.find_match(
                cand.value, abs_tol=abs_tol, rel_tol=rel_tol
            ) or raw_derived.find_match(cand.value, abs_tol=abs_tol, rel_tol=rel_tol)
        if source is not None:
            matched.append(
                NumberEvidence(raw_token=cand.raw_token, value=cand.value, source=source)
            )
        else:
            ungrounded_numbers.append(cand.value)
            ungrounded_tokens.append(cand.raw_token)

    return NumberGroundingReport(
        passed=not ungrounded_numbers,
        matched=tuple(matched),
        ungrounded_numbers=tuple(ungrounded_numbers),
        ungrounded_tokens=tuple(ungrounded_tokens),
    )


def format_grounded_fallback_summary(
    objects: Sequence[DataObjectMeta],
    store: ParquetStore,
    *,
    max_rows: int = 10,
) -> str:
    if max_rows < 0:
        raise ValueError("max_rows must be non-negative.")
    if not objects:
        return "暂无可用查询结果数据。"
    sections: list[str] = []
    for meta in objects:
        columns = tuple(col.name for col in meta.columns)
        rows = store.read_rows(meta, limit=max_rows)
        lines = [f"### 数据对象: {meta.obj_id}"]
        if not rows:
            lines.append("（查询返回空结果）")
        else:
            lines.append("| " + " | ".join(columns) + " |")
            lines.append("| " + " | ".join("---" for _ in columns) + " |")
            for row in rows:
                cells = [_format_cell(row.get(col)).replace("|", "\\|") for col in columns]
                lines.append("| " + " | ".join(cells) + " |")
            if meta.row_count > len(rows):
                lines.append("（已截断展示部分明细，完整数据保留于对应结果对象中）")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
