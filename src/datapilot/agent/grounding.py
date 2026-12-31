"""Semantics-aware 0-Token numeric grounding gate and deterministic fallback renderer."""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from datapilot.core.contracts import DataObjectMeta

GroundingSeverity = Literal["pass", "soft_warn", "hard_block"]

PAIRWISE_FULL_ROW_LIMIT = 50
ABS_ROUNDING_TOLERANCE = 0.02
REL_ROUNDING_TOLERANCE = 0.005  # 0.5%

__all__ = [
    "ABS_ROUNDING_TOLERANCE",
    "ExtractedNumber",
    "GroundingCheckResult",
    "GroundingSeverity",
    "MaterializedDataObject",
    "PAIRWISE_FULL_ROW_LIMIT",
    "REL_ROUNDING_TOLERANCE",
    "ValidNumberPool",
    "build_valid_number_pool",
    "extract_answer_numbers",
    "render_deterministic_fallback",
    "render_soft_grounding_appendix",
    "verify_answer_numbers",
]


@dataclass(frozen=True, slots=True)
class MaterializedDataObject:
    """In-memory materialized query result backing 0-Token grounding and eval grading."""

    meta: DataObjectMeta
    rows: tuple[dict[str, Any], ...]
    display_rows: tuple[dict[str, str | None], ...]
    freshness_notices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExtractedNumber:
    """One business numeric mention extracted from an assistant response."""

    raw: str
    value: float
    is_percent: bool = False
    is_percentage_point: bool = False
    is_exact_plain_int: bool = False
    is_high_risk_format: bool = False


def _sorted_contains_within_tolerance(sorted_vals: Sequence[float], target: float) -> bool:
    if not sorted_vals:
        return False
    pos = bisect.bisect_left(sorted_vals, target)
    if pos < len(sorted_vals) and _within_tolerance(target, sorted_vals[pos]):
        return True
    if pos > 0 and _within_tolerance(target, sorted_vals[pos - 1]):
        return True
    return False


@dataclass(slots=True)
class ValidNumberPool:
    """Additivity-stratified pool for plain numbers, percent-only ratios, IDs, and poison values."""

    plain_values: list[float] = field(default_factory=list)
    percent_only_values: list[float] = field(default_factory=list)
    exact_id_values: set[int] = field(default_factory=set)
    forbidden_values: list[float] = field(default_factory=list)
    _plain_sorted: list[float] | None = field(default=None, init=False, repr=False)
    _pct_sorted: list[float] | None = field(default=None, init=False, repr=False)
    _forbidden_sorted: list[float] | None = field(default=None, init=False, repr=False)

    def add_plain(self, value: float) -> None:
        if math.isfinite(value):
            self.plain_values.append(value)
            self._plain_sorted = None

    def add_percent_only(self, value: float) -> None:
        if math.isfinite(value):
            self.percent_only_values.append(value)
            self._pct_sorted = None

    def add_exact_id(self, value: int) -> None:
        self.exact_id_values.add(value)

    def add_forbidden(self, value: float) -> None:
        if math.isfinite(value):
            self.forbidden_values.append(value)
            self._forbidden_sorted = None

    def _ensure_sorted(self) -> tuple[list[float], list[float]]:
        if self._plain_sorted is None:
            self._plain_sorted = sorted(set(self.plain_values))
        if self._pct_sorted is None:
            self._pct_sorted = sorted(set(self.percent_only_values))
        return self._plain_sorted, self._pct_sorted

    def _ensure_forbidden_sorted(self) -> list[float]:
        if self._forbidden_sorted is None:
            self._forbidden_sorted = sorted(set(self.forbidden_values))
        return self._forbidden_sorted

    def matches(self, ext: ExtractedNumber) -> bool:
        """Return True if ext matches any valid value within rounding/scale tolerances."""
        if ext.is_exact_plain_int and int(ext.value) in self.exact_id_values:
            return True

        plain_sorted, pct_sorted = self._ensure_sorted()
        candidates = [ext.value]
        if ext.is_percent or ext.is_percentage_point:
            candidates.append(ext.value / 100.0)

        for cand in candidates:
            if _sorted_contains_within_tolerance(plain_sorted, cand):
                return True
        if ext.is_percent:
            if _sorted_contains_within_tolerance(pct_sorted, ext.value):
                return True
        return False

    def matches_forbidden(self, ext: ExtractedNumber) -> bool:
        """Return True if ext hits a forbidden non-additive SUM/AVG or semi-additive SUM poison."""
        forbidden_sorted = self._ensure_forbidden_sorted()
        if not forbidden_sorted:
            return False
        candidates = [ext.value]
        if ext.is_percent or ext.is_percentage_point:
            candidates.append(ext.value / 100.0)
        return any(_sorted_contains_within_tolerance(forbidden_sorted, cand) for cand in candidates)


@dataclass(frozen=True, slots=True)
class GroundingCheckResult:
    """Deterministic outcome of tiered 0-Token answer_numbers verification."""

    passed: bool
    severity: GroundingSeverity = "pass"
    extracted_numbers: tuple[ExtractedNumber, ...] = ()
    ungrounded_numbers: tuple[str, ...] = ()
    hard_block_numbers: tuple[str, ...] = ()
    soft_warn_numbers: tuple[str, ...] = ()


def _within_tolerance(a: float, b: float) -> bool:
    diff = abs(a - b)
    if diff <= ABS_ROUNDING_TOLERANCE:
        return True
    denom = abs(b)
    if denom > 0.0 and (diff / denom) <= REL_ROUNDING_TOLERANCE:
        return True
    return False


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        val = float(value)
        return val if math.isfinite(val) else None
    return None


# Precompiled skip patterns for non-statistical labels (masked before extraction).
_SKIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # ISO / slash / 3-part dot dates & optional timestamps (never eats NNNN.NN)
    re.compile(
        r"(?<!\d)(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])"
        r"(?:[-/](?:0?[1-9]|[12]\d|3[01])(?:[T\s]\d{2}:\d{2}(?::\d{2})?)?)?(?!\d)"
    ),
    re.compile(r"(?<!\d)(?:19|20)\d{2}\.(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])(?!\d)"),
    # Short calendar month-day dates without year (e.g. 06-15, 06/16); requires 2-digit month/day
    # so expressions like "1-3" or "5/2" are not accidentally masked.
    re.compile(r"(?<!\d)(?:0[1-9]|1[0-2])[-/](?:0[1-9]|[12]\d|3[01])(?!\d)"),
    # Chinese dates, years, and calendar months (e.g. 2026年6月1日, 2026年, 6月1日, 5月)
    re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]"),
    re.compile(r"(?<!\d)(?:0?[1-9]|1[0-2])\s*月(?![0-9])"),
    # Quarters (Q1, Q2, Q1-Q3)
    re.compile(r"(?<![A-Za-z0-9])Q[1-4](?:\s*[-~至到]\s*Q?[1-4])?(?![A-Za-z0-9])"),
    # Cohort day tags (D0, D6, D29, D89, D179, D0/D6/D29/D89, Day 7)
    re.compile(r"(?<![A-Za-z0-9])[Dd]\d{1,3}(?:\s*[-/~至到]\s*[Dd]?\d{1,3})*(?![A-Za-z0-9])"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])day\s*\d{1,3}(?![A-Za-z0-9_])"),
    # Masked privacy values (e.g. 138****5678, a***@example.com); requires >=3 stars so
    # Markdown bold wrappers like **55,621.74** are never sliced.
    re.compile(r"(?<![A-Za-z0-9*])[A-Za-z0-9]+\*{3,}[A-Za-z0-9@._-]*(?![A-Za-z0-9*])"),
    # Technical identifiers containing digits (e.g. roi_6, ltv_29, obj_1, ga4, ltv91, v1)
    # Negative lookahead prevents masking compact KPI values like "ROI999.99%" or "LTV50%".
    re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_]*_\d+[A-Za-z0-9_]*(?![A-Za-z0-9_])"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9_])(?:ga|ltv|roi|http|sql|utf|obj|rev|ret|v|t|p)\d+"
        r"(?!\.\d)(?![A-Za-z0-9_%％])"
    ),
    # Markdown ordered lists / headings at start of line (e.g. "1. ", "2) ", "## 1. ")
    re.compile(r"(?m)^\s*(?:#{1,6}\s+)?\d+[.、)]\s+"),
    # Parenthesized item numbers like "(1)" or "（2）"
    re.compile(r"[（(]\d{1,2}[)）]"),
    # Project / account / ID / ordinal labels (e.g. 项目 1-3, 项目 1、2 和 3, 第 1 期, 第 3 行)
    re.compile(
        r"(?:项目|Project|project_id|账户|客户|计划|广告组|系列|ID|id|编号|第|期次)"
        r"\s*[#：:=]?\s*\d+(?:\s*(?:[-~至到、,，]|和|与|及)\s*\d+)*"
        r"(?:\s*(?:期|周|名|位|个|天|日|行))?"
    ),
    # Top N / ranking / structural result-table counts / time window hints
    # Deliberately excludes business KPI nouns (个/位/次/条) after 共/共有 to prevent bypass.
    re.compile(r"(?i)(?<![A-Za-z0-9_])top\s*\d+(?![A-Za-z0-9_])"),
    re.compile(r"(?:前|后)\s*\d+\s*(?:名|位|项|行|条|张|列)"),
    re.compile(r"(?:共|共有|返回|查出|展示|截断至)\s*\d+\s*(?:行|列|张表|条记录|个字段|条数据)"),
    re.compile(r"(?:连续|近|过去|最近)\s*\d+\s*(?:天|日|周|个月|期|年)"),
    # Explicit duration / period / structural SQL-schema counters (e.g. 30天, 5 维键, 2 跳)
    re.compile(r"(?<![0-9A-Za-z_.])\d+\s*(?:天|日|周|个月|期|小时|分钟|秒)(?![0-9])"),
    re.compile(r"(?<![0-9A-Za-z_.])\d+\s*(?:维键|维|键|跳|层|步|张表|张)(?![0-9])"),
    re.compile(r"(?<![0-9A-Za-z_.])\d+\s*ms(?![A-Za-z0-9_])"),
    # Explicit unit-conversion / percentage scaling factors directly after math operators
    re.compile(r"[×*÷/]\s*(?:1,000,000|1000000|1,000|1000|100)(?:\.0+)?[%％]?(?![0-9A-Za-z_])"),
    # Backtick code spans with SQL / column / status / formula expressions (e.g. `status = 0`)
    re.compile(
        r"`[^`\n]*(?:=|_|table|select|from|where|sum\(|round\(|coalesce\(|nullif\(|/)[^`\n]*`",
        re.IGNORECASE,
    ),
)

_NUMBER_TOKEN_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_.])|(?<=[A-Za-z])(?=[+-]?[$¥€£]?(?:\d+(?:\.\d+)?[%％]|\d+\.\d+)))"
    r"(?:(?P<sign_pre>[-+])(?P<currency_post>[$¥€£])?"
    r"|(?P<currency_pre>[$¥€£])(?P<sign_post>[-+])?)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<unit>%|％|个百分点|百分点|pp|亿|千万|百万|万|千)?"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_PLAIN_DISPLAY_NUMBER_RE = re.compile(
    r"^\s*(?P<sign>[-+])?\s*[$¥€£]?\s*"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?P<pct>%|％)?\s*$"
)

_UNIT_SCALES: dict[str, float] = {
    "千": 1_000.0,
    "万": 10_000.0,
    "百万": 1_000_000.0,
    "千万": 10_000_000.0,
    "亿": 100_000_000.0,
}


def _mask_non_stat_spans(text: str) -> str:
    chars = list(text)
    for pattern in _SKIP_PATTERNS:
        for match in pattern.finditer(text):
            start, end = match.span()
            for i in range(start, end):
                if chars[i] != "\n":
                    chars[i] = " "
    return "".join(chars)


def extract_answer_numbers(text: str) -> tuple[ExtractedNumber, ...]:
    """Extract business numeric mentions from text while skipping dates, IDs, and tags."""
    if not text or not text.strip():
        return ()
    masked = _mask_non_stat_spans(text)
    extracted: list[ExtractedNumber] = []
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        raw_num = match.group("num").replace(",", "")
        try:
            base = float(raw_num)
        except ValueError:
            continue
        if not math.isfinite(base):
            continue
        sign_raw = match.group("sign_pre") or match.group("sign_post")
        sign = -1.0 if sign_raw == "-" else 1.0
        unit_raw = match.group("unit") or ""
        unit_cf = unit_raw.casefold()
        currency = match.group("currency_pre") or match.group("currency_post") or ""
        is_percent = unit_raw in ("%", "％")
        is_pp = unit_cf in ("个百分点", "百分点", "pp")
        scale = _UNIT_SCALES.get(unit_raw, 1.0)
        value = sign * base * scale
        is_exact_plain_int = (
            not unit_raw and not currency and sign_raw is None and "." not in raw_num
        )
        is_high_risk_format = bool(
            currency
            or is_percent
            or is_pp
            or unit_raw
            or "." in raw_num
            or "," in match.group("num")
            or abs(value) >= 100.0
        )
        extracted.append(
            ExtractedNumber(
                raw=match.group(0).strip(),
                value=value,
                is_percent=is_percent,
                is_percentage_point=is_pp,
                is_exact_plain_int=is_exact_plain_int,
                is_high_risk_format=is_high_risk_format,
            )
        )
    return tuple(extracted)


def _extract_constant_numbers(texts: Sequence[str]) -> list[float]:
    """Extract numeric constants documented in retrieved semantic rules/formulas."""
    constants: list[float] = []
    for text in texts:
        if not text:
            continue
        for match in _NUMBER_TOKEN_RE.finditer(text):
            raw_num = match.group("num").replace(",", "")
            try:
                base = float(raw_num)
            except ValueError:
                continue
            if not math.isfinite(base):
                continue
            sign_raw = match.group("sign_pre") or match.group("sign_post")
            sign = -1.0 if sign_raw == "-" else 1.0
            unit = match.group("unit") or ""
            scale = _UNIT_SCALES.get(unit, 1.0)
            val = sign * base * scale
            constants.append(val)
            if unit in ("%", "％"):
                constants.append(val / 100.0)
    return constants


def _iter_comparison_pairs(values: Sequence[float]) -> list[tuple[float, float]]:
    """Return allowed (a, b) comparison pairs: all pairs for <=50 rows, O(N) for >50 rows."""
    n = len(values)
    if n < 2:
        return []
    if n <= PAIRWISE_FULL_ROW_LIMIT:
        pairs: list[tuple[float, float]] = []
        for i in range(n):
            for j in range(i + 1, n):
                pairs.append((values[i], values[j]))
        return pairs

    # Large table (>50 rows): O(N) meaningful pairs only — adjacent, first-vs-last, min-vs-max.
    pairs = [(values[i], values[i + 1]) for i in range(n - 1)]
    pairs.append((values[0], values[-1]))
    min_v = min(values)
    max_v = max(values)
    pairs.append((min_v, max_v))
    return pairs


def _add_display_value_to_pool(display_val: str | None, pool: ValidNumberPool) -> None:
    if not display_val:
        return
    m = _PLAIN_DISPLAY_NUMBER_RE.match(display_val)
    if not m:
        return
    try:
        base = float(m.group("num").replace(",", ""))
    except ValueError:
        return
    sign = -1.0 if m.group("sign") == "-" else 1.0
    val = sign * base
    pool.add_plain(val)
    pool.add_plain(abs(val))
    if m.group("pct"):
        pool.add_plain(val / 100.0)
        pool.add_plain(abs(val / 100.0))


def build_valid_number_pool(
    data_objects: Sequence[MaterializedDataObject],
    *,
    retrieved_constant_texts: Sequence[str] = (),
) -> ValidNumberPool:
    """Build the semantics-aware valid number pool strictly honoring column additivity.

    - When data_objects is empty (0-query path): only retrieved rule/formula constants enter pool.
    - When data_objects is non-empty: only query outputs and additivity-permitted derivations enter.
    """
    pool = ValidNumberPool()
    if not data_objects:
        for const in _extract_constant_numbers(retrieved_constant_texts):
            pool.add_plain(const)
            pool.add_plain(abs(const))
        return pool

    forbidden_candidates: list[float] = []

    for obj in data_objects:
        col_metas = {c.key: c for c in obj.meta.columns}
        col_keys = [c.key for c in obj.meta.columns]
        if not col_keys and obj.rows:
            col_keys = list(obj.rows[0].keys())

        for key in col_keys:
            meta = col_metas.get(key)
            if meta is not None and meta.is_masked:
                continue

            key_cf = key.casefold()
            col_cf = (meta.column_name or "").casefold() if meta is not None else ""
            is_discrete_id_col = (
                meta is not None
                and meta.additivity is None
                and meta.unit is None
                and (
                    meta.has_value_anchors
                    or key_cf == "id"
                    or key_cf.endswith("_id")
                    or col_cf == "id"
                    or col_cf.endswith("_id")
                )
            )
            if is_discrete_id_col:
                for row in obj.rows:
                    val = _to_finite_float(row.get(key))
                    if val is not None and val.is_integer():
                        pool.add_exact_id(int(val))
                continue

            unit_cf = (meta.unit or "").strip().casefold() if meta is not None else ""
            additivity = meta.additivity if meta is not None else None
            col_vals: list[float] = []

            for row in obj.rows:
                val = _to_finite_float(row.get(key))
                if val is not None:
                    col_vals.append(val)
                    pool.add_plain(val)
                    pool.add_plain(abs(val))
                    if unit_cf == "ratio_0_1":
                        pool.add_plain(val * 100.0)
                        pool.add_plain(abs(val * 100.0))
                    elif unit_cf in ("percent", "pct", "%"):
                        pool.add_plain(val / 100.0)
                        pool.add_plain(abs(val / 100.0))

            for disp_row in obj.display_rows:
                _add_display_value_to_pool(disp_row.get(key), pool)

            if len(col_vals) < 2:
                continue

            # Additivity-gated operators: SUM / AVG / share ONLY for additive columns.
            if additivity == "additive":
                total = sum(col_vals)
                avg = total / len(col_vals)
                pool.add_plain(total)
                pool.add_plain(abs(total))
                pool.add_plain(avg)
                pool.add_plain(abs(avg))
                if total != 0.0:
                    for val in col_vals:
                        share_pct = (val / total) * 100.0
                        pool.add_percent_only(share_pct)
                        pool.add_percent_only(abs(share_pct))
            elif additivity == "non_additive":
                bad_sum = sum(col_vals)
                bad_avg = bad_sum / len(col_vals)
                for bad_val in (bad_sum, abs(bad_sum), bad_avg, abs(bad_avg)):
                    forbidden_candidates.append(bad_val)
                    if unit_cf == "ratio_0_1":
                        forbidden_candidates.append(bad_val * 100.0)
            elif additivity == "semi_additive":
                bad_sum = sum(col_vals)
                for bad_val in (bad_sum, abs(bad_sum)):
                    forbidden_candidates.append(bad_val)
                    if unit_cf == "ratio_0_1":
                        forbidden_candidates.append(bad_val * 100.0)

            # Diff & relative change allowed across all additivity levels, bounded for >50 rows.
            # Relative changes go into percent_only_values so bare decimals like "0.50" never
            # masquerade as a valid un-percented average of [0.40, 0.60].
            for a, b in _iter_comparison_pairs(col_vals):
                diff = b - a
                pool.add_plain(diff)
                pool.add_plain(-diff)
                if unit_cf == "ratio_0_1":
                    pool.add_plain(diff * 100.0)
                    pool.add_plain(-diff * 100.0)
                if a != 0.0:
                    rel_ab = ((b - a) / abs(a)) * 100.0
                    pool.add_percent_only(rel_ab)
                    pool.add_percent_only(abs(rel_ab))
                if b != 0.0:
                    rel_ba = ((a - b) / abs(b)) * 100.0
                    pool.add_percent_only(rel_ba)
                    pool.add_percent_only(abs(rel_ba))

    if forbidden_candidates:
        plain_sorted, _ = pool._ensure_sorted()
        for cand in forbidden_candidates:
            if not _sorted_contains_within_tolerance(plain_sorted, cand):
                pool.add_forbidden(cand)

    return pool


def verify_answer_numbers(
    answer_text: str,
    data_objects: Sequence[MaterializedDataObject],
    *,
    retrieved_constant_texts: Sequence[str] = (),
) -> GroundingCheckResult:
    """Verify answer numbers with tiered severity (hard_block vs soft_warn).

    - hard_block: 0-query high-risk fabricated KPIs, or non-additive SUM/AVG & semi-additive SUM.
    - soft_warn: other high-risk unmatched numbers when real DataObjects exist (never wipes text).
    - Bare small conversational integers (<100 without currency/decimal/percent/scale/comma)
      are not flagged to prevent regex false positives on phrasing like "2 个核心市场".
    """
    extracted = extract_answer_numbers(answer_text)
    if not extracted:
        return GroundingCheckResult(
            passed=True,
            severity="pass",
            extracted_numbers=(),
            ungrounded_numbers=(),
        )

    pool = build_valid_number_pool(
        data_objects,
        retrieved_constant_texts=retrieved_constant_texts,
    )
    hard_block: list[str] = []
    soft_warn: list[str] = []
    seen_hard: set[str] = set()
    seen_soft: set[str] = set()
    has_data = bool(data_objects)

    for ext in extracted:
        if pool.matches(ext):
            continue
        if not has_data:
            if ext.is_high_risk_format and ext.raw not in seen_hard:
                seen_hard.add(ext.raw)
                hard_block.append(ext.raw)
            continue

        if pool.matches_forbidden(ext):
            if ext.raw not in seen_hard:
                seen_hard.add(ext.raw)
                hard_block.append(ext.raw)
        elif ext.is_high_risk_format:
            if ext.raw not in seen_soft and ext.raw not in seen_hard:
                seen_soft.add(ext.raw)
                soft_warn.append(ext.raw)

    ungrounded: list[str] = []
    seen_all: set[str] = set()
    for raw in (*hard_block, *soft_warn):
        if raw not in seen_all:
            seen_all.add(raw)
            ungrounded.append(raw)

    severity: GroundingSeverity = (
        "hard_block" if hard_block else ("soft_warn" if soft_warn else "pass")
    )
    return GroundingCheckResult(
        passed=(severity == "pass"),
        severity=severity,
        extracted_numbers=extracted,
        ungrounded_numbers=tuple(ungrounded),
        hard_block_numbers=tuple(hard_block),
        soft_warn_numbers=tuple(soft_warn),
    )


def _render_markdown_table(
    latest: MaterializedDataObject,
    *,
    max_rows: int = 40,
) -> list[str]:
    lines: list[str] = []
    rows_to_render: Sequence[dict[str, Any]] = (
        latest.display_rows if latest.display_rows else latest.rows
    )
    if not rows_to_render:
        lines.append(f"查询 `{latest.meta.obj_id}` 返回空结果（0 行）。")
    else:
        cols = latest.meta.columns
        keys = [c.key for c in cols] if cols else list(rows_to_render[0].keys())
        headers = [c.display_name for c in cols] if cols else keys
        lines.append("")
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join("---" for _ in headers) + " |")
        for row in rows_to_render[:max_rows]:
            cells = [
                "-"
                if row.get(k) is None
                else str(row.get(k)).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
                for k in keys
            ]
            lines.append("| " + " | ".join(cells) + " |")
        if latest.meta.row_count > max_rows:
            lines.append(
                f"\n（结果共 {latest.meta.row_count} 行，上方仅展示前 {max_rows} 行精确数据。）"
            )

    if latest.meta.yellow_reasons:
        lines.append("\n提示（探索计算口径）：" + "；".join(latest.meta.yellow_reasons))
    if latest.freshness_notices:
        lines.append("\n数据时效提醒：" + "；".join(latest.freshness_notices))
    return lines


def select_non_empty_leaf_objects(
    data_objects: Sequence[MaterializedDataObject],
    *,
    fallback_to_last: bool = False,
) -> list[MaterializedDataObject]:
    """Select non-empty leaf DataObjects (filtering empty tables & consumed DuckDB parents)."""
    if not data_objects:
        return []
    non_empty = [obj for obj in data_objects if obj.meta.row_count > 0 or len(obj.rows) > 0]
    if not non_empty:
        return [data_objects[-1]] if fallback_to_last else []
    consumed_parents = {pid for obj in data_objects for pid in obj.meta.parent_obj_ids}
    leaves = [obj for obj in non_empty if obj.meta.obj_id not in consumed_parents]
    return leaves or ([data_objects[-1]] if fallback_to_last else non_empty)


def render_deterministic_fallback(
    data_objects: Sequence[MaterializedDataObject],
    *,
    reason: str = "",
    max_rows: int = 40,
) -> str:
    """Render deterministic Fail-Closed refusal or exact leaf tables on hard_block/brake."""
    if not data_objects:
        detail = f"（{reason}）" if reason else ""
        return (
            f"抱歉，本轮未能获取可验证的有效查询结果{detail}。"
            "为确保数据严谨，已停止生成推测性数字，请补充或确认查询范围、权限或业务口径后重试。"
        )

    selected = select_non_empty_leaf_objects(data_objects, fallback_to_last=True)
    lines: list[str] = []
    if reason:
        lines.append(f"已按确定性实查结果直接展示（{reason}）：")
    else:
        lines.append("已按确定性实查结果直接展示：")
    if len(selected) == 1:
        lines.extend(_render_markdown_table(selected[0], max_rows=max_rows))
    else:
        for idx, obj in enumerate(selected, start=1):
            lines.append(f"\n### 【结果 {idx}：{obj.meta.obj_id}】")
            lines.extend(_render_markdown_table(obj, max_rows=max_rows))
    return "\n".join(lines)


def render_soft_grounding_appendix(
    data_objects: Sequence[MaterializedDataObject],
    ungrounded_numbers: Sequence[str],
    *,
    max_rows: int = 40,
) -> str:
    """Render a non-destructive gentle verification note + exact leaf tables for soft_warn."""
    if not data_objects:
        return ""
    selected = select_non_empty_leaf_objects(data_objects, fallback_to_last=True)
    listed = "、".join(f"`{n}`" for n in ungrounded_numbers[:8])
    header = (
        "\n\n---\n"
        f"> **数据核对提示**：正文中部分数字（{listed}）未能自动匹配到原始结果表，"
        "以下附本轮数仓实查精确结果供对照："
    )
    lines = [header]
    if len(selected) == 1:
        lines.extend(_render_markdown_table(selected[0], max_rows=max_rows))
    else:
        for idx, obj in enumerate(selected, start=1):
            lines.append(f"\n### 【结果 {idx}：{obj.meta.obj_id}】")
            lines.extend(_render_markdown_table(obj, max_rows=max_rows))
    return "\n".join(lines)
