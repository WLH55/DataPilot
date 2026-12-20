"""Compact PromptComposer assembling fixed prefix, semantic assets, and history."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from datapilot.agent.state import ProtectedWorkingMemory
from datapilot.agent.tools import DEFAULT_ATOMIC_TOOLS
from datapilot.core.contracts import Additivity, ChartType
from datapilot.core.security import RowFilter

_CORE_DISCIPLINE = (
    "You are DataPilot, a read-only enterprise data analysis agent.\n"
    "Core discipline:\n"
    "- Always call `retrieve_context` first to inspect authorized tables, certified metrics, "
    "and active business rules before writing SQL.\n"
    "- If `retrieve_context` returns no authorized tables or missing required definitions, "
    "refuse honestly without guessing table names or fabricating SQL/numbers.\n"
    "- Ground every reported number strictly in observed DataObject outputs; "
    "never invent figures, columns, or tables.\n"
    "- Follow retrieved certified metric expressions, additivity rules "
    "(additive / semi_additive / non_additive), and active business rules.\n"
    "- Never output executable JavaScript, HTML script tags, or executable Python."
)

_CHART_SELECTION_RULES = (
    "Chart selection rules (7 ChartType values):\n"
    f"- Trends, comparisons & single KPIs: `{ChartType.LINE.value}` (temporal trend), "
    f"`{ChartType.BAR.value}` (category comparison), `{ChartType.DUAL_AXIS.value}` "
    f"(two numeric scales via y + y2), `{ChartType.KPI_CARD.value}` (single scalar metric, no x).\n"
    "- Composition (strictly additive metrics; never stack or pie non_additive ratios): "
    f"`{ChartType.STACKED_BAR.value}` (multi-series breakdown), "
    f"`{ChartType.PIE.value}` (part-of-whole share).\n"
    f"- Exact detail: `{ChartType.TABLE.value}` (exact tabular detail, always eligible)."
)

_TOOL_RULES: Mapping[str, str] = {
    "retrieve_context": (
        "- `retrieve_context`: Fetch authorized tables, certified metrics, business rules, "
        "and value anchors before writing SQL."
    ),
    "run_warehouse_sql": (
        "- `run_warehouse_sql`: Execute read-only SELECT/WITH SQL on an authorized warehouse "
        "table with explicit bare-column partition predicates; returns a Parquet `obj_id` "
        "and bounded preview."
    ),
    "run_duckdb_sql": (
        "- `run_duckdb_sql`: Run local read-only SQL over `obj_id` datasets for joins, "
        "ratios, or secondary aggregations without re-querying the warehouse."
    ),
    "render_report_block": (
        "- `render_report_block`: Emit a pure-data `ChartSpec` referencing a DataObject `obj_id` "
        "and eligible `chart_type`."
    ),
}


def _format_row_filters(filters: Sequence[RowFilter]) -> str:
    parts: list[str] = []
    for rf in filters:
        if rf.op == "eq":
            parts.append(f"{rf.column}={rf.values[0]!r}")
        else:
            vals = ", ".join(repr(v) for v in rf.values)
            parts.append(f"{rf.column} IN ({vals})")
    return "; ".join(parts)


class ComposedPrompt(BaseModel):
    """Ordered prompt separating protected system/semantic context from truncatable history."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    static_prefix_message: dict[str, Any]
    working_memory_message: dict[str, Any]
    protected_messages: tuple[dict[str, Any], ...]
    history_messages: tuple[dict[str, Any], ...]
    all_messages: tuple[dict[str, Any], ...]


class PromptComposer:
    """Compose fixed prefix + semantic working board + conversation history + current turn."""

    def build_static_prefix(
        self,
        *,
        active_tools: Sequence[str] = DEFAULT_ATOMIC_TOOLS,
    ) -> dict[str, Any]:
        """Build byte-stable static system message."""
        active_set = {tool.strip() for tool in active_tools if tool.strip()}
        sections: list[str] = [_CORE_DISCIPLINE, _CHART_SELECTION_RULES]
        tool_lines: list[str] = []
        for tool_name in DEFAULT_ATOMIC_TOOLS:
            if tool_name in active_set:
                tool_lines.append(_TOOL_RULES[tool_name])
        for tool_name in sorted(active_set - set(DEFAULT_ATOMIC_TOOLS)):
            tool_lines.append(f"- `{tool_name}`: Invoke according to its JSON tool schema.")
        if tool_lines:
            sections.append("Active tools:\n" + "\n".join(tool_lines))
        return {"role": "system", "content": "\n\n".join(sections)}

    def build_working_memory_message(
        self,
        working_memory: ProtectedWorkingMemory,
    ) -> dict[str, Any]:
        """Build semantic assets and live DataObjects board (never truncated)."""
        sections: list[str] = [
            f"[Semantic Context | semantic_version={working_memory.semantic_version}]"
        ]
        if working_memory.visible_tables:
            sections.append(
                "### Authorized Visible Tables\n" + ", ".join(working_memory.visible_tables)
            )
        if working_memory.tables:
            table_lines: list[str] = []
            for table in working_memory.tables:
                meta_parts = [f"role={table.table_role}", f"dialect={table.dialect}"]
                if table.partition_column:
                    span = (
                        f", max_span={table.max_partition_span_days}d"
                        if table.max_partition_span_days is not None
                        else ""
                    )
                    meta_parts.append(
                        f"partition={table.partition_column}({table.partition_format}{span})"
                    )
                if table.required_filters:
                    meta_parts.append(
                        f"required_filters=[{_format_row_filters(table.required_filters)}]"
                    )
                header = f"- `{table.table_fqn}` ({'; '.join(meta_parts)})"
                if table.description:
                    header += f": {table.description}"
                table_lines.append(header)
                if table.columns:
                    col_parts: list[str] = []
                    for col in table.columns:
                        tags: list[str] = [col.data_type]
                        if col.additivity is not Additivity.NONE:
                            tags.append(col.additivity.value)
                        if col.is_partition_key:
                            tags.append("PARTITION")
                        if col.is_primary_key:
                            tags.append("PK")
                        if col.is_pii or col.is_forbidden:
                            tags.append("FORBIDDEN")
                        col_parts.append(f"{col.column_name}({','.join(tags)})")
                    table_lines.append("  columns: " + ", ".join(col_parts))
            sections.append("### Retrieved Tables\n" + "\n".join(table_lines))
        if working_memory.metrics:
            metric_lines: list[str] = []
            for metric in working_memory.metrics:
                head = (
                    f"- `{metric.name}`"
                    + (f" ({metric.display_name})" if metric.display_name else "")
                    + f" [status={metric.status}, additivity={metric.additivity.value}"
                    + (f", unit={metric.unit}" if metric.unit else "")
                    + "]"
                )
                if metric.expression:
                    head += f": formula=`{metric.expression}`"
                if metric.description:
                    head += f" — {metric.description}"
                metric_lines.append(head)
                for route in sorted(metric.routes, key=lambda item: item.priority):
                    route_parts = [f"p{route.priority} -> `{route.table_fqn}`"]
                    if route.expression:
                        route_parts.append(f"expr=`{route.expression}`")
                    if route.grain:
                        route_parts.append(f"grain=({', '.join(route.grain)})")
                    if route.filters:
                        route_parts.append(f"filters=[{_format_row_filters(route.filters)}]")
                    metric_lines.append("  route: " + " | ".join(route_parts))
            sections.append("### Certified Metrics & Routes\n" + "\n".join(metric_lines))
        if working_memory.terms:
            term_lines = [
                f"- `{term.name}`"
                + (f" ({term.display_name})" if term.display_name else "")
                + (f": {term.description}" if term.description else "")
                for term in working_memory.terms
            ]
            sections.append("### Business Terms\n" + "\n".join(term_lines))
        if working_memory.rules:
            rule_lines = [
                f"- [{rule.severity.upper()}] `{rule.rule_key}` {rule.name}: {rule.rule_body}"
                for rule in working_memory.rules
            ]
            sections.append("### Active Business Rules & Caveats\n" + "\n".join(rule_lines))
        if working_memory.value_anchors:
            anchor_lines = [
                f"- `{anchor.table_fqn}.{anchor.column_name}` = `{anchor.raw_value}`"
                + (f" ({anchor.display_label})" if anchor.display_label else "")
                for anchor in working_memory.value_anchors
            ]
            sections.append("### Verified Value Anchors\n" + "\n".join(anchor_lines))
        if working_memory.fewshots:
            shot_lines = [
                f"- Q: {shot.question} | SQL ({shot.dialect}): `{shot.sql}`"
                for shot in working_memory.fewshots
            ]
            sections.append("### Certified Few-Shot Exemplars\n" + "\n".join(shot_lines))
        if working_memory.catalog_directory:
            sections.append(
                "### Catalog Directory\n"
                + "\n".join(f"- {entry}" for entry in working_memory.catalog_directory)
            )
        if working_memory.data_objects:
            obj_lines: list[str] = []
            for obj in working_memory.data_objects:
                cols = ", ".join(
                    f"{c.name}:{c.data_type.value}"
                    + (f"({c.additivity.value})" if c.additivity is not Additivity.NONE else "")
                    for c in obj.columns
                )
                obj_lines.append(
                    f"- `{obj.obj_id}` [source={obj.source_kind}, rows={obj.row_count}] "
                    f"columns=[{cols}]"
                )
            sections.append("### Active DataObjects\n" + "\n".join(obj_lines))
        return {"role": "system", "content": "\n\n".join(sections)}

    def compose(
        self,
        working_memory: ProtectedWorkingMemory,
        history_messages: Sequence[Mapping[str, Any]],
        *,
        active_tools: Sequence[str] = DEFAULT_ATOMIC_TOOLS,
    ) -> ComposedPrompt:
        """Assemble static prefix, semantic context board, and history/turn messages."""
        static_msg = self.build_static_prefix(active_tools=active_tools)
        working_msg = self.build_working_memory_message(working_memory)
        protected: tuple[dict[str, Any], ...] = (static_msg, working_msg)
        copied_history = tuple(copy.deepcopy(dict(msg)) for msg in history_messages)
        return ComposedPrompt(
            static_prefix_message=static_msg,
            working_memory_message=working_msg,
            protected_messages=protected,
            history_messages=copied_history,
            all_messages=(*protected, *copied_history),
        )


__all__ = ["ComposedPrompt", "PromptComposer"]
