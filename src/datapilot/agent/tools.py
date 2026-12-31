"""Read-only atomic Agent tools, visualization/HITL helpers, and incremental GuardrailContext."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from pydantic import TypeAdapter, ValidationError

from datapilot.agent.budget import (
    MAX_TOOL_CELL_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_PREVIEW_ROWS,
    truncate_rows_preview,
    truncate_tool_payload,
)
from datapilot.agent.grounding import MaterializedDataObject
from datapilot.agent.prompts import DomainSummary
from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta
from datapilot.core.errors import DataPilotError
from datapilot.core.visualization import ReportBlock, validate_report_blocks
from datapilot.data.guardrails.models import GuardedQueryResult, GuardrailContext
from datapilot.llm.chat import ToolDefinition
from datapilot.semantic.assets import (
    ColumnAsset,
    CompositeMetricAsset,
    JoinAsset,
    MetricAsset,
    RuleAsset,
    SingleMetricAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
)
from datapilot.semantic.bm25 import MatchedValueAnchor
from datapilot.semantic.join_graph import JoinPathsResult
from datapilot.semantic.retriever import (
    AccessScope,
    RetrievalResult,
    TableDetailView,
    TableExpandResult,
)

__all__ = [
    "ASK_USER_TOOL_DEFINITION",
    "AgentPorts",
    "AgentToolExecutor",
    "RENDER_REPORT_BLOCK_TOOL_DEFINITION",
    "TOOL_DEFINITIONS",
    "ToolArgumentError",
    "ToolExecutionOutcome",
    "compress_columns_for_llm",
    "parse_ask_user_arguments",
]

_REPORT_BLOCKS_ADAPTER: TypeAdapter[list[ReportBlock]] = TypeAdapter(list[ReportBlock])

_INDEXED_COL_RE = re.compile(r"^(?P<prefix>.+?)_(?P<idx>\d+)$")
MAX_REFERENCE_SQL_CHARS = 3_000
_INDEXED_ADDITIVE_TERM_SRC = (
    r"(?:COALESCE\s*\(\s*[A-Za-z_][A-Za-z0-9_.]*_\d+\s*,\s*0(?:\.0+)?\s*\)"
    r"|[A-Za-z_][A-Za-z0-9_.]*_\d+)"
)
_INDEXED_SUM_CHAIN_RE = re.compile(
    rf"{_INDEXED_ADDITIVE_TERM_SRC}(?:\s*\+\s*{_INDEXED_ADDITIVE_TERM_SRC}){{9,}}",
    re.IGNORECASE,
)
_TERM_IDENT_IDX_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)_(\d+)")

TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="retrieve_context",
        description=(
            "按自然语言查询语义层，返回匹配的业务指标、数据表、字段、业务规则、编码值锚点、"
            "已认证案例与局部连表路网，并将授权表/列加入当前查询视野白名单。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "提炼后的干净语义检索词（含核心指标、维度、过滤概念等）",
                },
                "domain_code": {
                    "type": "string",
                    "description": "可选，明确指定报表模块代码以锁定单一模块",
                },
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="expand_table",
        description=(
            "翻阅指定数据表的完整授权字段清单、值编码字典、绑定业务规则、水位线与直连 Join 边，"
            "并将该表完整合并进当前查询视野白名单。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "domain_code": {"type": "string", "description": "报表模块代码"},
                "table_ref": {
                    "type": "string",
                    "description": "完整表标识，格式 '{datasource}:{db}.{table}'",
                },
            },
            "required": ["domain_code", "table_ref"],
        },
    ),
    ToolDefinition(
        name="find_join_paths",
        description="查询同一模块下两张表之间最多 5 跳的合法候选连表路径（支持分页）。",
        parameters={
            "type": "object",
            "properties": {
                "domain_code": {"type": "string", "description": "报表模块代码"},
                "from_table": {"type": "string", "description": "起点表标识 table_ref"},
                "to_table": {"type": "string", "description": "终点表标识 table_ref"},
                "max_hops": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "description": "最大跳数（默认 5）",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "分页偏移量（默认 0）",
                },
            },
            "required": ["domain_code", "from_table", "to_table"],
        },
    ),
    ToolDefinition(
        name="run_warehouse_sql",
        description=(
            "在只读数仓上经五道 AST 护栏、RLS 自动注入、EXPLAIN 成本预检与中文翻译安全执行 "
            "SELECT 查询；全量结果落盘为不可变 Parquet DataObject，回传前 40 行预览与列元数据。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "单条只读 SELECT / WITH / UNION 查询"},
                "domain_code": {"type": "string", "description": "报表模块代码"},
                "datasource_code": {
                    "type": "string",
                    "description": "可选，模块含多数据源时显式指定数据源编码",
                },
            },
            "required": ["sql", "domain_code"],
        },
    ),
    ToolDefinition(
        name="run_duckdb_sql",
        description=(
            "在瞬时只读 DuckDB 物理沙箱中对当前会话已产出且未截断的有效 DataObject"
            "（如 obj_1、obj_2）执行跨表关联、排序、透视、占比或衍生指标二次计算，"
            "结果落盘为新的不可变 Parquet DataObject。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": (
                        "单条只读 DuckDB SELECT / WITH / UNION 查询，FROM/JOIN 仅引用有效 obj_id"
                    ),
                },
                "column_labels": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": (
                        "可选，仅为新造衍生列补充中文表头名（键为 SQL 输出列名，值为中文名）"
                    ),
                },
            },
            "required": ["sql"],
        },
    ),
)

RENDER_REPORT_BLOCK_TOOL_DEFINITION = ToolDefinition(
    name="render_report_block",
    description=(
        "批量原子提交可视化报告块（kpi 指标卡、chart 图表、table 交互数据表），"
        "所有指标与图表均严格绑定当前会话有效 DataObject 的列，严禁静态手填数值或 JS 表达式。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "blocks": {
                "type": "array",
                "minItems": 1,
                "description": "按展示顺序排列的报告块列表，整批原子校验通过后立即渲染",
                "items": {
                    "type": "object",
                    "properties": {
                        "block_id": {
                            "type": "string",
                            "description": "本轮唯一的块标识，如 blk_kpi_1、blk_chart_1",
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["kpi", "chart", "table"],
                            "description": "报告块类型",
                        },
                        "title": {"type": "string", "description": "报告块中文标题"},
                        "obj_id": {
                            "type": "string",
                            "description": "绑定的当前会话有效数据对象 ID（如 obj_1）",
                        },
                        "metrics": {
                            "type": "array",
                            "description": "kind='kpi' 时必填：列绑定指标卡数组（严禁静态数值）",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "column_key": {"type": "string"},
                                    "label": {"type": "string"},
                                    "row_index": {"type": "integer", "minimum": 0},
                                    "delta_column_key": {"type": "string"},
                                    "delta_label": {"type": "string"},
                                },
                                "required": ["column_key", "label"],
                            },
                        },
                        "chart_spec": {
                            "type": "object",
                            "description": "kind='chart' 时必填：纯数据图表规格（严禁 JS）",
                            "properties": {
                                "chart_type": {
                                    "type": "string",
                                    "enum": [
                                        "table",
                                        "kpi",
                                        "bar",
                                        "horizontal_bar",
                                        "line",
                                        "area",
                                        "stacked_bar",
                                        "stacked_area",
                                        "pie",
                                        "donut",
                                        "dual_axis",
                                        "scatter",
                                    ],
                                },
                                "encodings": {
                                    "type": "object",
                                    "properties": {
                                        "x": {"type": "string"},
                                        "y": {"type": "array", "items": {"type": "string"}},
                                        "y2": {"type": "array", "items": {"type": "string"}},
                                        "series": {"type": "string"},
                                    },
                                },
                                "sort_by": {
                                    "type": "object",
                                    "properties": {
                                        "field": {"type": "string"},
                                        "direction": {"type": "string", "enum": ["asc", "desc"]},
                                    },
                                    "required": ["field"],
                                },
                                "top_n": {"type": "integer", "minimum": 1, "maximum": 200},
                                "stacked": {"type": "boolean"},
                                "smooth": {"type": "boolean"},
                            },
                            "required": ["chart_type", "encodings"],
                        },
                        "columns": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "kind='table' 时可选：指定展示列 key 顺序",
                        },
                        "default_page_size": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 200,
                            "description": "kind='table' 时可选：每页行数（默认 50）",
                        },
                    },
                    "required": ["block_id", "kind", "title", "obj_id"],
                },
            }
        },
        "required": ["blocks"],
    },
)

ASK_USER_TOOL_DEFINITION = ToolDefinition(
    name="ask_user",
    description=(
        "在深度分析遇到开放式大问题或关键口径歧义时暂停会话，向用户展示分析大纲要点与"
        "快捷选项并等待用户确认后原位续跑；若需求已明确则直接查数分析，单轮最多调用 1 次。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "向用户提出的简明中文确认问题或大纲引导语",
            },
            "outline": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 8,
                "description": "可选，拟执行的 3~4 条结构化分析大纲步骤",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 6,
                "description": "可选，供用户一键点击确认或偏好的 2~4 个快捷回复选项",
            },
        },
        "required": ["question"],
    },
)


def parse_ask_user_arguments(
    args: Mapping[str, Any],
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Validate and normalize ask_user tool arguments."""
    raw_q = args.get("question")
    if not isinstance(raw_q, str) or not raw_q.strip():
        raise ToolArgumentError("参数 'question' 必须为非空字符串")
    question = raw_q.strip()

    raw_outline = args.get("outline")
    outline_items: list[str] = []
    if raw_outline is not None:
        if not isinstance(raw_outline, list):
            raise ToolArgumentError("参数 'outline' 必须为字符串数组")
        for item in raw_outline[:8]:
            if isinstance(item, str) and item.strip():
                outline_items.append(item.strip())

    raw_options = args.get("options")
    option_items: list[str] = []
    if raw_options is not None:
        if not isinstance(raw_options, list):
            raise ToolArgumentError("参数 'options' 必须为字符串数组")
        for item in raw_options[:6]:
            if isinstance(item, str) and item.strip():
                option_items.append(item.strip())

    return question, tuple(outline_items), tuple(option_items)


class ToolArgumentError(ValueError):
    """Raised when LLM-supplied tool call arguments are missing or invalid."""


@runtime_checkable
class AgentPorts(Protocol):
    """Dependency-inverted ports injected into AgentRunner by api/deps.py or tests."""

    async def list_published_domains(self, access_scope: AccessScope) -> list[DomainSummary]:
        """List active published domains visible under access_scope."""

    async def retrieve_context(
        self,
        query: str,
        *,
        domain_code: str | None = None,
        access_scope: AccessScope,
    ) -> RetrievalResult:
        """Execute Gate-1 hybrid semantic retrieval."""

    async def expand_table(
        self,
        domain_code: str,
        table_ref: str,
        *,
        access_scope: AccessScope,
    ) -> TableExpandResult:
        """Expand one table's authorized schema, value anchors, rules, and 1-hop joins."""

    async def find_join_paths(
        self,
        domain_code: str,
        from_table: str,
        to_table: str,
        *,
        max_hops: int = 5,
        max_paths: int = 5,
        offset: int = 0,
        access_scope: AccessScope,
    ) -> JoinPathsResult:
        """Find candidate legal join paths between two tables."""

    async def run_warehouse_sql(
        self,
        sql: str,
        *,
        domain_code: str,
        datasource_code: str | None = None,
        context: GuardrailContext,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        """Run SQL strictly through SafeQueryExecutor using the session's GuardrailContext."""

    async def run_duckdb_sql(
        self,
        sql: str,
        *,
        session_id: str,
        available_objects: Mapping[str, DataObjectMeta],
        context: GuardrailContext,
        access_scope_hash: str,
        column_labels: Mapping[str, str] | None = None,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        """Run secondary analytical SQL over valid session DataObjects in ephemeral DuckDB."""

    async def save_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[ColumnDisplayMeta],
    ) -> str | None:
        """Persist a DataObject's masked rows as an immutable Zstd Parquet file."""

    async def read_data_object_rows(
        self,
        session_id: str,
        obj_id: str,
    ) -> list[dict[str, Any]] | None:
        """Read rows from a persisted session Parquet file, or None if unavailable."""

    async def delete_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
    ) -> bool:
        """Delete a persisted session Parquet file when invalidated."""

    async def rebuild_guardrail_context(
        self,
        domain_code: str,
        visible_table_refs: Sequence[str],
        *,
        access_scope: AccessScope,
        reference_now: datetime | None = None,
    ) -> GuardrailContext:
        """Rebuild GuardrailContext live from current active release, drift, and watermarks."""

    async def get_current_watermarks(
        self,
        table_refs: Sequence[str],
    ) -> dict[str, str | None]:
        """Fetch live watermark_date values for the requested table_refs."""


@dataclass(frozen=True, slots=True)
class ToolExecutionOutcome:
    """Normalized outcome produced by executing one atomic tool call."""

    content: str
    is_error: bool = False
    is_sql_failure: bool = False
    fold_summary: str = ""
    event_summary: str = ""
    event_data: Mapping[str, Any] = field(default_factory=dict)


def _format_single_column(col: ColumnAsset) -> dict[str, Any]:
    item: dict[str, Any] = {"col": col.column_name, "name": col.name}
    if col.additivity:
        item["additivity"] = col.additivity
    if col.unit:
        item["unit"] = col.unit
    if col.conversion_hint:
        item["hint"] = col.conversion_hint
    if col.rls_dimension:
        item["rls"] = col.rls_dimension
    if col.privacy != "normal":
        item["privacy"] = col.privacy
    return item


def compress_columns_for_llm(columns: Sequence[ColumnAsset]) -> list[dict[str, Any]]:
    """Compress wide sequential numbered columns (e.g. col_0..col_179) generically for LLM view.

    GuardrailContext always retains the full unmodified ColumnAsset objects.
    """
    grouped_indexed: dict[
        tuple[str, str | None, str | None, str, str | None, str | None],
        list[tuple[int, ColumnAsset]],
    ] = {}
    plain_cols: list[ColumnAsset] = []

    for col in columns:
        m = _INDEXED_COL_RE.match(col.column_name)
        if m is not None and str(int(m.group("idx"))) == m.group("idx"):
            sig = (
                m.group("prefix"),
                col.unit,
                col.additivity,
                col.privacy,
                col.rls_dimension,
                col.conversion_hint,
            )
            grouped_indexed.setdefault(sig, []).append((int(m.group("idx")), col))
        else:
            plain_cols.append(col)

    out: list[dict[str, Any]] = [_format_single_column(c) for c in plain_cols]
    for (prefix, unit, additivity, privacy, rls_dim, conv_hint), items in sorted(
        grouped_indexed.items(), key=lambda kv: kv[0][0]
    ):
        items.sort(key=lambda pair: pair[0])
        # Partition into contiguous integer runs.
        runs: list[list[tuple[int, ColumnAsset]]] = []
        for idx, col in items:
            if runs and idx == runs[-1][-1][0] + 1:
                runs[-1].append((idx, col))
            else:
                runs.append([(idx, col)])
        for run in runs:
            if len(run) >= 4:
                start_idx = run[0][0]
                end_idx = run[-1][0]
                entry: dict[str, Any] = {
                    "col_pattern": f"{prefix}_{{{start_idx}..{end_idx}}}",
                    "count": len(run),
                    "sample_name": run[0][1].name,
                }
                if additivity:
                    entry["additivity"] = additivity
                if unit:
                    entry["unit"] = unit
                if conv_hint:
                    entry["hint"] = conv_hint
                if privacy != "normal":
                    entry["privacy"] = privacy
                if rls_dim:
                    entry["rls"] = rls_dim
                out.append(entry)
            else:
                for _idx, col in run:
                    out.append(_format_single_column(col))
    return out


def _serialize_table_view(tv: TableDetailView) -> dict[str, Any]:
    item: dict[str, Any] = {
        "table_ref": tv.table.table_ref,
        "table_fqn": tv.table.table_fqn,
        "name": tv.table.name,
        "columns": compress_columns_for_llm(tv.columns),
    }
    if tv.table.grain:
        item["grain"] = tv.table.grain
    if tv.table.partition_column:
        item["partition_column"] = tv.table.partition_column
    if tv.watermark_date:
        item["watermark_date"] = tv.watermark_date
    if tv.table.lookback_days:
        item["lookback_days"] = tv.table.lookback_days
    if tv.table.default_filter:
        item["default_filter"] = tv.table.default_filter
    return item


def _fold_indexed_sum_chains(sql: str, *, min_run_indices: int = 10) -> str:
    """Fold long sequential indexed '+' chains (e.g. col_0..col_179) while keeping short runs."""

    def _replace_chain(match: re.Match[str]) -> str:
        raw_terms = [t.strip() for t in match.group(0).split("+")]
        parsed: list[tuple[int, str, str]] = []
        for term in raw_terms:
            m = _TERM_IDENT_IDX_RE.search(term)
            if m is None:
                return match.group(0)
            idx_str = m.group(2)
            idx_val = int(idx_str)
            if str(idx_val) != idx_str:
                return match.group(0)
            tpl = term[: m.start(2)] + "{i}" + term[m.end(2) :]
            parsed.append((idx_val, tpl, term))

        groups: list[tuple[int, tuple[str, ...], list[str]]] = []
        for idx_val, tpl, term in parsed:
            if groups and groups[-1][0] == idx_val:
                prev_idx, prev_tpls, prev_raws = groups[-1]
                groups[-1] = (prev_idx, (*prev_tpls, tpl), [*prev_raws, term])
            else:
                groups.append((idx_val, (tpl,), [term]))

        out_parts: list[str] = []
        pos = 0
        total_groups = len(groups)
        while pos < total_groups:
            tpl_sig = groups[pos][1]
            end = pos + 1
            while (
                end < total_groups
                and groups[end][1] == tpl_sig
                and groups[end][0] == groups[end - 1][0] + 1
            ):
                end += 1
            if end - pos >= min_run_indices:
                out_parts.extend(groups[pos][2])
                out_parts.extend(groups[pos + 1][2])
                mid_start = groups[pos + 2][0]
                mid_end = groups[end - 2][0]
                out_parts.append(f"/* ... same pattern for indices {mid_start}..{mid_end} ... */")
                out_parts.extend(groups[end - 1][2])
                pos = end
            else:
                out_parts.extend(groups[pos][2])
                pos += 1
        return " + ".join(out_parts)

    return _INDEXED_SUM_CHAIN_RE.sub(_replace_chain, sql)


def _compress_sql_for_llm(sql: str, *, max_chars: int = MAX_REFERENCE_SQL_CHARS) -> str:
    """Compress oversized wide-column reference SQLs cleanly without breaking identifiers."""
    if len(sql) <= max_chars:
        return sql

    folded = _fold_indexed_sum_chains(sql)
    if len(folded) <= max_chars:
        return folded

    half = max((max_chars - 64) // 2, 120)
    head = folded[:half]
    if half < len(folded) and not folded[half].isspace():
        ws_pos = max(head.rfind(" "), head.rfind("\n"), head.rfind("\t"))
        if ws_pos > len(head) - 80 and ws_pos > 0:
            head = head[:ws_pos]
    head = head.rstrip()

    tail_start = len(folded) - half
    tail = folded[tail_start:]
    if tail_start > 0 and not folded[tail_start - 1].isspace():
        candidates = [p for p in (tail.find(" "), tail.find("\n"), tail.find("\t")) if 0 <= p < 80]
        if candidates:
            tail = tail[min(candidates) + 1 :]
    tail = tail.lstrip()

    omitted = max(len(folded) - len(head) - len(tail), 0)
    return f"{head}\n/* ... {omitted} chars omitted ... */\n{tail}"


def _serialize_metric(metric: MetricAsset) -> dict[str, Any]:
    base: dict[str, Any] = {
        "code": metric.code,
        "name": metric.name,
        "kind": metric.kind,
        "additivity": metric.additivity,
    }
    if metric.unit:
        base["unit"] = metric.unit
    if metric.description:
        base["desc"] = metric.description
    if isinstance(metric, SingleMetricAsset):
        base["routes"] = [
            {
                "table_ref": r.table_ref,
                "expr": r.expression,
                **({"filter": r.filter} if r.filter else {}),
            }
            for r in metric.routes
        ]
    elif isinstance(metric, CompositeMetricAsset):
        base["algorithm"] = metric.algorithm
        if metric.depends_on_tables:
            base["tables"] = list(metric.depends_on_tables)
        if metric.depends_on_metrics:
            base["deps"] = list(metric.depends_on_metrics)
        base["reference_sql"] = _compress_sql_for_llm(metric.reference_sql)
    return base


def _serialize_join(join: JoinAsset) -> dict[str, Any]:
    on_str = " AND ".join(f"{c.left_column}={c.right_column}" for c in join.on)
    item: dict[str, Any] = {
        "left": join.left_table_ref,
        "right": join.right_table_ref,
        "on": on_str,
        "cardinality": join.cardinality,
    }
    if join.extra_condition:
        item["extra"] = join.extra_condition
    if join.note:
        item["note"] = join.note
    return item


def _serialize_rule(rule: RuleAsset) -> dict[str, Any]:
    item: dict[str, Any] = {
        "code": rule.code,
        "name": rule.name,
        "desc": rule.description,
    }
    if rule.sql_condition:
        item["sql"] = rule.sql_condition
    return item


def _serialize_vq(vq: VerifiedQueryAsset) -> dict[str, Any]:
    return {"code": vq.code, "q": vq.question, "sql": _compress_sql_for_llm(vq.sql)}


def _serialize_value_anchor(anchor: MatchedValueAnchor | ValueAnchorAsset) -> dict[str, Any]:
    return {
        "table_ref": anchor.table_ref,
        "col": anchor.column_name,
        "raw": anchor.raw_value,
        "label": anchor.label,
    }


def _collect_retrieval_constant_texts(result: RetrievalResult) -> list[str]:
    texts: list[str] = []
    for rule in result.rules:
        texts.append(rule.description)
        if rule.sql_condition:
            texts.append(rule.sql_condition)
    for metric in result.metrics:
        if metric.description:
            texts.append(metric.description)
        if isinstance(metric, SingleMetricAsset):
            for r in metric.routes:
                texts.append(r.expression)
                if r.filter:
                    texts.append(r.filter)
        else:
            texts.append(metric.algorithm)
            texts.append(metric.reference_sql)
    for tv in result.tables:
        for col in tv.columns:
            if col.conversion_hint:
                texts.append(col.conversion_hint)
            if col.description:
                texts.append(col.description)
    return texts


def _require_non_empty_str(args: Mapping[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ToolArgumentError(f"缺少必填非空字符串参数 '{key}'")
    return val.strip()


def _optional_str(args: Mapping[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ToolArgumentError(f"参数 '{key}' 必须为字符串")
    cleaned = val.strip()
    return cleaned or None


def _optional_int(
    args: Mapping[str, Any],
    key: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ToolArgumentError(f"参数 '{key}' 必须为整数")
    if not (minimum <= val <= maximum):
        raise ToolArgumentError(f"参数 '{key}' 必须在 {minimum}~{maximum} 之间")
    return val


def _optional_str_mapping(args: Mapping[str, Any], key: str) -> dict[str, str] | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, Mapping):
        raise ToolArgumentError(f"参数 '{key}' 必须为键值字符串映射对象")
    out: dict[str, str] = {}
    for k, v in val.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ToolArgumentError(f"参数 '{key}' 的键与值均须为字符串")
        ck, cv = k.strip(), v.strip()
        if ck and cv:
            out[ck] = cv
    return out or None


def _parse_obj_seq(obj_id: str) -> int:
    suffix = obj_id.removeprefix("obj_")
    return int(suffix) if suffix.isdigit() else 0


class AgentToolExecutor:
    """Stateful per-turn executor for read-only warehouse/DuckDB, semantic, and report tools."""

    def __init__(
        self,
        *,
        ports: AgentPorts,
        initial_context: GuardrailContext,
        preferred_domain_code: str | None = None,
        max_sql_rows: int = 10_000,
        session_id: str = "ephemeral",
        access_scope_hash: str | None = None,
        existing_objects: Sequence[DataObjectMeta] = (),
        parquet_ttl_hours: int = 24,
        enable_visualization: bool = False,
        load_historical_objects: (
            Callable[[], Awaitable[Sequence[MaterializedDataObject]]] | None
        ) = None,
    ) -> None:
        self._ports = ports
        self._guardrail_context = initial_context
        self._preferred_domain_code = preferred_domain_code
        self._max_sql_rows = max_sql_rows
        self._session_id = session_id
        self._access_scope_hash = access_scope_hash
        self._parquet_ttl_hours = parquet_ttl_hours
        self._enable_visualization = enable_visualization
        self._load_historical_objects = load_historical_objects
        self._next_obj_seq = (
            max((_parse_obj_seq(m.obj_id) for m in existing_objects), default=0) + 1
        )
        self._session_objects: dict[str, DataObjectMeta] = {m.obj_id: m for m in existing_objects}
        self._materialized_objects: list[MaterializedDataObject] = []
        self._report_blocks: list[ReportBlock] = []
        self._pre_revision_blocks: list[ReportBlock] = []
        self._replace_blocks_on_next_submit = False
        self._retrieved_constant_texts: list[str] = []
        self._executed_sqls: list[dict[str, Any]] = []

    def begin_judge_revision(self) -> None:
        """Snapshot pre-revision blocks and replace them cleanly if resubmitted."""
        self._pre_revision_blocks = list(self._report_blocks)
        self._replace_blocks_on_next_submit = True

    def rollback_judge_revision(self) -> None:
        """Restore pre-revision report blocks when a judge revision is aborted."""
        self._report_blocks = list(self._pre_revision_blocks)
        self._pre_revision_blocks = []
        self._replace_blocks_on_next_submit = False

    @property
    def has_pending_block_replacement(self) -> bool:
        """Return True if revision started without a subsequent successful block submission."""
        return self._replace_blocks_on_next_submit

    def clear_stale_pre_revision_blocks(self) -> bool:
        """Drop stale pre-revision blocks when revision changed data without re-charting."""
        if not self._replace_blocks_on_next_submit:
            return False
        had_stale = bool(self._report_blocks)
        self._report_blocks = []
        self._pre_revision_blocks = []
        self._replace_blocks_on_next_submit = False
        return had_stale

    @property
    def guardrail_context(self) -> GuardrailContext:
        """Current incrementally merged Gate-1/Gate-2 GuardrailContext."""
        return self._guardrail_context

    @property
    def materialized_objects(self) -> tuple[MaterializedDataObject, ...]:
        """All successful DataObjects produced during this turn."""
        return tuple(self._materialized_objects)

    @property
    def report_blocks(self) -> tuple[ReportBlock, ...]:
        """All validated ReportBlocks accepted during this turn."""
        return tuple(self._report_blocks)

    @property
    def data_object_metas(self) -> tuple[DataObjectMeta, ...]:
        """Lightweight metadata manifests for all successful DataObjects produced this turn."""
        return tuple(obj.meta for obj in self._materialized_objects)

    @property
    def retrieved_constant_texts(self) -> tuple[str, ...]:
        """Rule and metric formula texts retrieved during this turn."""
        return tuple(self._retrieved_constant_texts)

    @property
    def executed_sqls(self) -> tuple[dict[str, Any], ...]:
        """Ordered trace of every warehouse/DuckDB SQL invocation."""
        return tuple(self._executed_sqls)

    async def execute(self, tool_name: str, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        """Validate arguments and dispatch one atomic tool call."""
        if tool_name == "retrieve_context":
            return await self._run_retrieve_context(args)
        if tool_name == "expand_table":
            return await self._run_expand_table(args)
        if tool_name == "find_join_paths":
            return await self._run_find_join_paths(args)
        if tool_name == "run_warehouse_sql":
            return await self._run_warehouse_sql(args)
        if tool_name == "run_duckdb_sql":
            return await self._run_duckdb_sql(args)
        if tool_name == "render_report_block" and self._enable_visualization:
            return await self._run_render_report_block(args)
        raise ToolArgumentError(f"未知工具名: '{tool_name}'")

    async def _run_retrieve_context(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        query = _require_non_empty_str(args, "query")
        domain_code = _optional_str(args, "domain_code") or self._preferred_domain_code
        try:
            res = await self._ports.retrieve_context(
                query,
                domain_code=domain_code,
                access_scope=self._guardrail_context.access_scope,
            )
        except (DataPilotError, ValueError) as exc:
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "error", "error": str(exc)}),
                is_error=True,
                fold_summary=f"[已折叠: retrieve_context({query[:30]}) 失败]",
                event_summary=f"检索失败: {exc}",
                event_data={"status": "error"},
            )

        if res.status == "ok":
            if not self._guardrail_context.tables and self._guardrail_context.domain_code is None:
                self._guardrail_context = GuardrailContext.from_retrieval(
                    res,
                    access_scope=self._guardrail_context.access_scope,
                    reference_now=self._guardrail_context.reference_now,
                )
            else:
                self._guardrail_context = self._guardrail_context.merge_retrieval(res)
            self._retrieved_constant_texts.extend(_collect_retrieval_constant_texts(res))

        payload: dict[str, Any] = {
            "status": res.status,
            "retrieval_mode": res.retrieval_mode,
        }
        if res.domain is not None:
            payload["domain"] = {"code": res.domain.code, "name": res.domain.name}
        if res.warnings:
            payload["warnings"] = list(res.warnings)
        if res.clarification_candidates:
            payload["clarification_candidates"] = [
                {
                    "domain_code": c.domain_code,
                    "name": c.name,
                    "description": c.description,
                    "highlights": list(c.matched_highlights),
                }
                for c in res.clarification_candidates
            ]
        if res.rules:
            payload["rules"] = [_serialize_rule(r) for r in res.rules]
        if res.metrics:
            payload["metrics"] = [_serialize_metric(m) for m in res.metrics]
        if res.tables:
            payload["tables"] = [_serialize_table_view(tv) for tv in res.tables]
        if res.joins:
            payload["joins"] = [_serialize_join(j) for j in res.joins]
        if res.fallback_join_paths:
            payload["fallback_join_paths"] = [
                {
                    "from_table": group.from_table,
                    "to_table": group.to_table,
                    "has_more": group.has_more,
                    "paths": [
                        {
                            "hops": p.hops,
                            "tables": list(p.tables),
                            "edges": [_serialize_join(e) for e in p.edges],
                        }
                        for p in group.paths
                    ],
                }
                for group in res.fallback_join_paths
            ]
        if res.value_anchors:
            payload["value_anchors"] = [_serialize_value_anchor(a) for a in res.value_anchors]
        if res.verified_queries:
            payload["verified_queries"] = [_serialize_vq(vq) for vq in res.verified_queries]
        if res.blocked_assets:
            payload["blocked_assets"] = [
                {
                    "table_ref": b.table_ref,
                    "column_name": b.column_name,
                    "drift_kind": b.drift_kind,
                    "detail": b.detail,
                }
                for b in res.blocked_assets
            ]
        if res.catalog is not None:
            payload["catalog"] = {
                "tables": [{"table_ref": t.table_ref, "name": t.name} for t in res.catalog.tables],
                "metrics": [{"code": m.code, "name": m.name} for m in res.catalog.metrics],
            }

        domain_label = res.domain.code if res.domain is not None else "none"
        summary = (
            f"检索完成 ({res.status}, 模块={domain_label}, "
            f"命中 {len(res.tables)} 张表 / {len(res.metrics)} 个指标 / {len(res.rules)} 条规则)"
        )
        return ToolExecutionOutcome(
            content=truncate_tool_payload(payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            fold_summary=(
                f"[已折叠: retrieve_context 命中模块 {domain_label}，"
                f"{len(res.tables)} 张表、{len(res.metrics)} 个指标]"
            ),
            event_summary=summary,
            event_data={
                "status": res.status,
                "domain_code": res.domain.code if res.domain is not None else None,
                "table_count": len(res.tables),
                "metric_count": len(res.metrics),
                "rule_count": len(res.rules),
            },
        )

    async def _run_expand_table(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        domain_code = _require_non_empty_str(args, "domain_code")
        table_ref = _require_non_empty_str(args, "table_ref")
        try:
            expanded = await self._ports.expand_table(
                domain_code,
                table_ref,
                access_scope=self._guardrail_context.access_scope,
            )
        except (DataPilotError, ValueError) as exc:
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "error", "error": str(exc)}),
                is_error=True,
                fold_summary=f"[已折叠: expand_table({table_ref}) 失败]",
                event_summary=f"展开表失败: {exc}",
                event_data={"status": "error", "table_ref": table_ref},
            )

        self._guardrail_context = self._guardrail_context.merge_expand(expanded)
        for rule in expanded.rules:
            self._retrieved_constant_texts.append(rule.description)
            if rule.sql_condition:
                self._retrieved_constant_texts.append(rule.sql_condition)
        for col in expanded.table_view.columns:
            if col.conversion_hint:
                self._retrieved_constant_texts.append(col.conversion_hint)
            if col.description:
                self._retrieved_constant_texts.append(col.description)

        payload: dict[str, Any] = {
            "status": "ok",
            "domain_code": expanded.domain_code,
            "table": _serialize_table_view(expanded.table_view),
            "joins": [_serialize_join(j) for j in expanded.direct_joins],
            "rules": [_serialize_rule(r) for r in expanded.rules],
            "value_anchors": [_serialize_value_anchor(a) for a in expanded.value_anchors],
        }
        if expanded.blocked_assets:
            payload["blocked_assets"] = [
                {"column_name": b.column_name, "detail": b.detail} for b in expanded.blocked_assets
            ]

        col_cnt = len(expanded.table_view.columns)
        return ToolExecutionOutcome(
            content=truncate_tool_payload(payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            fold_summary=f"[已折叠: expand_table({table_ref}) 含 {col_cnt} 列，已并入视野白名单]",
            event_summary=f"已展开表 {table_ref}（{col_cnt} 个授权列）",
            event_data={"status": "ok", "table_ref": table_ref, "column_count": col_cnt},
        )

    async def _run_find_join_paths(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        domain_code = _require_non_empty_str(args, "domain_code")
        from_table = _require_non_empty_str(args, "from_table")
        to_table = _require_non_empty_str(args, "to_table")
        max_hops = _optional_int(args, "max_hops", default=5, minimum=1, maximum=5)
        offset = _optional_int(args, "offset", default=0, minimum=0, maximum=100)
        try:
            res = await self._ports.find_join_paths(
                domain_code,
                from_table,
                to_table,
                max_hops=max_hops,
                max_paths=5,
                offset=offset,
                access_scope=self._guardrail_context.access_scope,
            )
        except (DataPilotError, ValueError) as exc:
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "error", "error": str(exc)}),
                is_error=True,
                fold_summary=f"[已折叠: find_join_paths({from_table}->{to_table}) 失败]",
                event_summary=f"查找连表路径失败: {exc}",
                event_data={"status": "error"},
            )

        payload: dict[str, Any] = {
            "status": "ok",
            "from_table": res.from_table,
            "to_table": res.to_table,
            "has_more": res.has_more,
            "paths": [
                {
                    "hops": p.hops,
                    "tables": list(p.tables),
                    "edges": [_serialize_join(e) for e in p.edges],
                }
                for p in res.paths
            ],
        }
        return ToolExecutionOutcome(
            content=truncate_tool_payload(payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            fold_summary=(
                f"[已折叠: find_join_paths({from_table}->{to_table}) 找到 {len(res.paths)} 条路径]"
            ),
            event_summary=f"查到 {len(res.paths)} 条候选连表路径",
            event_data={"status": "ok", "path_count": len(res.paths)},
        )

    async def _run_warehouse_sql(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        sql = _require_non_empty_str(args, "sql")
        domain_code = _require_non_empty_str(args, "domain_code")
        datasource_code = _optional_str(args, "datasource_code")
        locked_domain = self._guardrail_context.domain_code
        if locked_domain is not None and locked_domain != domain_code:
            msg = (
                f"当前会话检索锁定的模块为 '{locked_domain}'，"
                f"与本次 SQL 传入的 domain_code='{domain_code}' 不一致，请使用正确模块重试"
            )
            self._executed_sqls.append(
                {
                    "sql": sql,
                    "domain_code": domain_code,
                    "status": "blocked",
                    "violation_codes": ["domain_mismatch"],
                    "row_count": 0,
                    "lane": "green",
                    "obj_id": None,
                    "error_message": msg,
                }
            )
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "blocked", "error_message": msg}),
                is_error=True,
                is_sql_failure=True,
                fold_summary="[已折叠: SQL domain_mismatch]",
                event_summary=f"SQL 模块不一致: {msg}",
                event_data={"status": "blocked", "violation_codes": ["domain_mismatch"]},
            )
        try:
            result = await self._ports.run_warehouse_sql(
                sql,
                domain_code=domain_code,
                datasource_code=datasource_code,
                context=self._guardrail_context,
                max_rows=self._max_sql_rows,
            )
        except (DataPilotError, ValueError) as exc:
            self._executed_sqls.append(
                {
                    "sql": sql,
                    "domain_code": domain_code,
                    "status": "execution_error",
                    "violation_codes": [],
                    "row_count": 0,
                    "lane": "green",
                    "obj_id": None,
                    "error_message": str(exc),
                }
            )
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "execution_error", "error": str(exc)}),
                is_error=True,
                is_sql_failure=True,
                fold_summary="[已折叠: SQL 执行异常]",
                event_summary=f"SQL 执行异常: {exc}",
                event_data={"status": "execution_error"},
            )

        if result.status != "ok":
            v_codes = [v.code for v in result.violations]
            self._executed_sqls.append(
                {
                    "sql": sql,
                    "domain_code": domain_code,
                    "status": result.status,
                    "violation_codes": v_codes,
                    "row_count": 0,
                    "lane": result.lane,
                    "obj_id": None,
                    "error_message": result.error_message,
                }
            )
            err_payload: dict[str, Any] = {
                "status": result.status,
                "error_message": result.error_message,
                "violations": [
                    {"code": v.code, "gate": v.gate, "message": v.message}
                    for v in result.violations
                ],
            }
            if result.cost_check is not None:
                err_payload["cost_check"] = {
                    "passed": result.cost_check.passed,
                    "reason": result.cost_check.reason,
                    "scanned_rows_estimate": result.cost_check.scanned_rows_estimate,
                    "max_hit_partitions": result.cost_check.max_hit_partitions,
                }
            return ToolExecutionOutcome(
                content=truncate_tool_payload(err_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
                is_error=True,
                is_sql_failure=True,
                fold_summary=f"[已折叠: SQL {result.status} ({','.join(v_codes) or 'error'})]",
                event_summary=f"SQL 未通过 ({result.status}): {result.error_message or ''}",
                event_data={"status": result.status, "violation_codes": v_codes},
            )

        obj_id = f"obj_{self._next_obj_seq}"
        self._next_obj_seq += 1
        parquet_uri = await self._ports.save_data_object_parquet(
            self._session_id,
            obj_id,
            result.rows,
            result.columns,
        )
        now_utc = datetime.now(UTC)
        wm_snapshot = {
            ref: self._guardrail_context.watermarks[ref]
            for ref in result.referenced_tables
            if ref in self._guardrail_context.watermarks
        }
        meta = DataObjectMeta(
            obj_id=obj_id,
            sql=sql,
            columns=result.columns,
            row_count=result.row_count,
            lane=result.lane,
            yellow_reasons=result.yellow_reasons,
            parquet_uri=parquet_uri,
            parent_obj_ids=(),
            referenced_tables=result.referenced_tables,
            domain_code=domain_code,
            source_kind="warehouse",
            is_truncated=result.is_truncated,
            datasource_code=datasource_code,
            watermark_snapshot=wm_snapshot,
            access_scope_hash=self._access_scope_hash,
            created_at=now_utc,
            expires_at=now_utc + timedelta(hours=self._parquet_ttl_hours),
        )
        mat = MaterializedDataObject(
            meta=meta,
            rows=result.rows,
            display_rows=result.display_rows,
            freshness_notices=tuple(n.message for n in result.freshness_notices),
        )
        self._session_objects[obj_id] = meta
        self._materialized_objects.append(mat)
        self._executed_sqls.append(
            {
                "tool": "run_warehouse_sql",
                "sql": sql,
                "domain_code": domain_code,
                "status": "ok",
                "violation_codes": [],
                "row_count": result.row_count,
                "is_truncated": result.is_truncated,
                "lane": result.lane,
                "obj_id": obj_id,
                "error_message": None,
            }
        )

        preview_display, rows_truncated = truncate_rows_preview(
            result.display_rows,
            max_rows=MAX_TOOL_PREVIEW_ROWS,
            max_cell_chars=MAX_TOOL_CELL_CHARS,
        )
        ok_payload: dict[str, Any] = {
            "status": "ok",
            "obj_id": obj_id,
            "lane": result.lane,
            "row_count": result.row_count,
            "is_truncated": result.is_truncated,
            "preview_truncated": rows_truncated or result.row_count > len(preview_display),
            "columns": [
                {
                    "key": c.key,
                    "display_name": c.display_name,
                    "unit": c.unit,
                    "additivity": c.additivity,
                    "value_type": c.value_type,
                    "semantic_role": c.semantic_role,
                    "lane": c.lane,
                }
                for c in result.columns
            ],
            "preview_display_rows": preview_display,
        }
        if result.is_truncated:
            ok_payload["truncation_warning"] = (
                f"结果已达单次拉数上限（{self._max_sql_rows} 行）并被截断，"
                "不可直接用于 run_duckdb_sql 做全量汇总；"
                "如需完整聚合请先在 SQL 中 GROUP BY 或缩小范围"
            )
        if result.yellow_reasons:
            ok_payload["yellow_reasons"] = list(result.yellow_reasons)
        if result.freshness_notices:
            ok_payload["freshness_notices"] = [n.message for n in result.freshness_notices]
        if result.empty_result_suggestions:
            ok_payload["empty_result_suggestions"] = [
                s.message for s in result.empty_result_suggestions
            ]

        lane_cn = "绿标" if result.lane == "green" else "黄标"
        trunc_suffix = "，已截断" if result.is_truncated else ""
        return ToolExecutionOutcome(
            content=truncate_tool_payload(ok_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            is_sql_failure=False,
            fold_summary=(
                f"[已折叠: {obj_id} 查出 {result.row_count} 行"
                f"（{lane_cn}{trunc_suffix}），详见最终结果清单]"
            ),
            event_summary=f"查出 {result.row_count} 行（{obj_id}，{lane_cn}{trunc_suffix}）",
            event_data={
                "status": "ok",
                "obj_id": obj_id,
                "row_count": result.row_count,
                "is_truncated": result.is_truncated,
                "lane": result.lane,
            },
        )

    async def _run_duckdb_sql(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        sql = _require_non_empty_str(args, "sql")
        column_labels = _optional_str_mapping(args, "column_labels")
        try:
            result = await self._ports.run_duckdb_sql(
                sql,
                session_id=self._session_id,
                available_objects=self._session_objects,
                context=self._guardrail_context,
                access_scope_hash=self._access_scope_hash or "",
                column_labels=column_labels,
                max_rows=self._max_sql_rows,
            )
        except (DataPilotError, ValueError) as exc:
            self._executed_sqls.append(
                {
                    "tool": "run_duckdb_sql",
                    "sql": sql,
                    "status": "execution_error",
                    "violation_codes": [],
                    "row_count": 0,
                    "lane": "green",
                    "obj_id": None,
                    "error_message": str(exc),
                }
            )
            return ToolExecutionOutcome(
                content=truncate_tool_payload({"status": "execution_error", "error": str(exc)}),
                is_error=True,
                is_sql_failure=True,
                fold_summary="[已折叠: DuckDB SQL 执行异常]",
                event_summary=f"DuckDB SQL 执行异常: {exc}",
                event_data={"status": "execution_error"},
            )

        if result.status != "ok":
            v_codes = [v.code for v in result.violations]
            self._executed_sqls.append(
                {
                    "tool": "run_duckdb_sql",
                    "sql": sql,
                    "status": result.status,
                    "violation_codes": v_codes,
                    "row_count": 0,
                    "lane": result.lane,
                    "obj_id": None,
                    "error_message": result.error_message,
                }
            )
            err_payload: dict[str, Any] = {
                "status": result.status,
                "error_message": result.error_message,
                "violations": [
                    {"code": v.code, "gate": v.gate, "message": v.message}
                    for v in result.violations
                ],
            }
            return ToolExecutionOutcome(
                content=truncate_tool_payload(err_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
                is_error=True,
                is_sql_failure=True,
                fold_summary=f"[已折叠: DuckDB {result.status} ({','.join(v_codes) or 'error'})]",
                event_summary=f"DuckDB 未通过 ({result.status}): {result.error_message or ''}",
                event_data={"status": result.status, "violation_codes": v_codes},
            )

        obj_id = f"obj_{self._next_obj_seq}"
        self._next_obj_seq += 1
        parquet_uri = await self._ports.save_data_object_parquet(
            self._session_id,
            obj_id,
            result.rows,
            result.columns,
        )
        now_utc = datetime.now(UTC)
        domain_code = self._guardrail_context.domain_code or self._preferred_domain_code
        meta = DataObjectMeta(
            obj_id=obj_id,
            sql=sql,
            columns=result.columns,
            row_count=result.row_count,
            lane=result.lane,
            yellow_reasons=result.yellow_reasons,
            parquet_uri=parquet_uri,
            parent_obj_ids=result.parent_obj_ids,
            referenced_tables=result.referenced_tables,
            domain_code=domain_code,
            source_kind="duckdb",
            is_truncated=result.is_truncated,
            watermark_snapshot=dict(result.watermark_snapshot),
            access_scope_hash=self._access_scope_hash,
            created_at=now_utc,
            expires_at=now_utc + timedelta(hours=self._parquet_ttl_hours),
        )
        mat = MaterializedDataObject(
            meta=meta,
            rows=result.rows,
            display_rows=result.display_rows,
            freshness_notices=(),
        )
        self._session_objects[obj_id] = meta
        self._materialized_objects.append(mat)
        self._executed_sqls.append(
            {
                "tool": "run_duckdb_sql",
                "sql": sql,
                "domain_code": domain_code,
                "status": "ok",
                "violation_codes": [],
                "row_count": result.row_count,
                "is_truncated": result.is_truncated,
                "lane": result.lane,
                "obj_id": obj_id,
                "parent_obj_ids": list(result.parent_obj_ids),
                "error_message": None,
            }
        )

        preview_display, rows_truncated = truncate_rows_preview(
            result.display_rows,
            max_rows=MAX_TOOL_PREVIEW_ROWS,
            max_cell_chars=MAX_TOOL_CELL_CHARS,
        )
        ok_payload: dict[str, Any] = {
            "status": "ok",
            "obj_id": obj_id,
            "parent_obj_ids": list(result.parent_obj_ids),
            "lane": result.lane,
            "row_count": result.row_count,
            "is_truncated": result.is_truncated,
            "preview_truncated": rows_truncated or result.row_count > len(preview_display),
            "columns": [
                {
                    "key": c.key,
                    "display_name": c.display_name,
                    "unit": c.unit,
                    "additivity": c.additivity,
                    "value_type": c.value_type,
                    "semantic_role": c.semantic_role,
                    "lane": c.lane,
                }
                for c in result.columns
            ],
            "preview_display_rows": preview_display,
        }
        if result.yellow_reasons:
            ok_payload["yellow_reasons"] = list(result.yellow_reasons)

        lane_cn = "绿标" if result.lane == "green" else "黄标"
        return ToolExecutionOutcome(
            content=truncate_tool_payload(ok_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            is_sql_failure=False,
            fold_summary=(
                f"[已折叠: DuckDB {obj_id} 产出 {result.row_count} 行（{lane_cn}），"
                f"父对象={','.join(result.parent_obj_ids)}]"
            ),
            event_summary=(
                f"DuckDB 产出 {result.row_count} 行（{obj_id}，{lane_cn}，"
                f"基于 {','.join(result.parent_obj_ids)}）"
            ),
            event_data={
                "status": "ok",
                "obj_id": obj_id,
                "parent_obj_ids": list(result.parent_obj_ids),
                "row_count": result.row_count,
                "is_truncated": result.is_truncated,
                "lane": result.lane,
            },
        )

    async def _run_render_report_block(self, args: Mapping[str, Any]) -> ToolExecutionOutcome:
        raw_blocks = args.get("blocks")
        if not isinstance(raw_blocks, list) or not raw_blocks:
            raise ToolArgumentError("参数 'blocks' 必须为非空报告块数组")

        try:
            parsed_blocks = _REPORT_BLOCKS_ADAPTER.validate_python(raw_blocks)
        except ValidationError as exc:
            violations = [
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
            ]
            err_payload = {
                "status": "validation_error",
                "error_message": "报告块格式校验未通过，整批已打回，请修正后重新提交完整 blocks",
                "violations": violations,
            }
            return ToolExecutionOutcome(
                content=truncate_tool_payload(err_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
                is_error=True,
                is_sql_failure=False,
                fold_summary=f"[已折叠: render_report_block 格式校验失败 ({len(violations)} 项)]",
                event_summary=f"报告块格式校验未通过（{len(violations)} 项问题）",
                event_data={
                    "status": "validation_error",
                    "violation_count": len(violations),
                    "violations": violations,
                },
            )

        objects_by_id: dict[str, DataObjectMeta] = {
            m.meta.obj_id: m.meta for m in self._materialized_objects
        }
        rows_by_id: dict[str, Sequence[Mapping[str, Any]]] = {
            m.meta.obj_id: m.rows for m in self._materialized_objects
        }
        needs_historical = any(b.obj_id not in objects_by_id for b in parsed_blocks)
        if needs_historical and self._load_historical_objects is not None:
            for hist_mat in await self._load_historical_objects():
                oid = hist_mat.meta.obj_id
                if oid not in objects_by_id:
                    objects_by_id[oid] = hist_mat.meta
                    rows_by_id[oid] = hist_mat.rows

        violations = validate_report_blocks(parsed_blocks, objects_by_id, rows_by_id)
        existing_block_ids = (
            set()
            if self._replace_blocks_on_next_submit
            else {b.block_id for b in self._report_blocks}
        )
        for idx, block in enumerate(parsed_blocks, start=1):
            if block.block_id in existing_block_ids:
                violations.append(f"第 {idx} 个块 ({block.block_id}): block_id 与本轮已提交块重复")

        if violations:
            err_payload = {
                "status": "validation_error",
                "error_message": "报告块整批校验未通过，未生成任何块，请按错误修正后重新提交",
                "violations": violations,
            }
            return ToolExecutionOutcome(
                content=truncate_tool_payload(err_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
                is_error=True,
                is_sql_failure=False,
                fold_summary=f"[已折叠: render_report_block 资格校验失败 ({len(violations)} 项)]",
                event_summary=f"报告块资格校验未通过（{len(violations)} 项问题）",
                event_data={
                    "status": "validation_error",
                    "violation_count": len(violations),
                    "violations": violations,
                },
            )

        replaced_previous = self._replace_blocks_on_next_submit and bool(self._report_blocks)
        if self._replace_blocks_on_next_submit:
            self._report_blocks = list(parsed_blocks)
            self._replace_blocks_on_next_submit = False
        else:
            self._report_blocks.extend(parsed_blocks)
        dumped_blocks = [b.model_dump(mode="json") for b in parsed_blocks]
        ok_payload = {
            "status": "ok",
            "accepted_count": len(dumped_blocks),
            "block_ids": [b["block_id"] for b in dumped_blocks],
            "replaced_previous": replaced_previous,
        }
        return ToolExecutionOutcome(
            content=truncate_tool_payload(ok_payload, max_chars=MAX_TOOL_OUTPUT_CHARS),
            is_error=False,
            is_sql_failure=False,
            fold_summary=f"[已折叠: render_report_block 已生成 {len(dumped_blocks)} 个报告块]",
            event_summary=f"已生成 {len(dumped_blocks)} 个可视化报告块",
            event_data={
                "status": "ok",
                "block_count": len(dumped_blocks),
                "blocks": dumped_blocks,
                "replaced_previous": replaced_previous,
            },
        )
