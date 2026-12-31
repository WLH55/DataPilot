"""Context budget accounting, tool truncation, Level-1 ~60% folding & Level-2 ~80% summary."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from datapilot.core.contracts import ChatMessage, DataObjectMeta, ExecutionMode
from datapilot.llm.chat import ModelRouter
from datapilot.observability import get_logger

logger = get_logger(__name__)

LEVEL1_PRUNE_RATIO = 0.60
LEVEL2_COMPRESS_RATIO = 0.80
MAX_TOOL_PREVIEW_ROWS = 40
MAX_TOOL_CELL_CHARS = 200
MAX_TOOL_OUTPUT_CHARS = 20_000
_MIN_FOLDABLE_TOOL_CHARS = 200
ROLLING_SUMMARY_PREFIX = "[早期对话滚动摘要]"
ACTIVE_OBJECTS_MANIFEST_PREFIX = "[系统上下文·当前会话有效数据对象清单]\n"
JUDGE_REVISION_PREFIX = "[独立审稿返工指令]"

__all__ = [
    "ACTIVE_OBJECTS_MANIFEST_PREFIX",
    "JUDGE_REVISION_PREFIX",
    "LEVEL1_PRUNE_RATIO",
    "LEVEL2_COMPRESS_RATIO",
    "MAX_TOOL_CELL_CHARS",
    "MAX_TOOL_OUTPUT_CHARS",
    "MAX_TOOL_PREVIEW_ROWS",
    "ROLLING_SUMMARY_PREFIX",
    "build_turn_context_message",
    "current_prompt_tokens",
    "effective_context_limit",
    "estimate_messages_tokens",
    "estimate_text_tokens",
    "format_active_objects_manifest",
    "maybe_compress_context_level2",
    "prune_old_tool_outputs",
    "split_messages_for_level2_compression",
    "truncate_cell_value",
    "truncate_rows_preview",
    "truncate_tool_payload",
]


def effective_context_limit(model_window: int, *, hard_cap: int | None = None) -> int:
    """Respect explicit model_window (>=1024); apply optional hard_cap only when specified."""
    clamped = max(model_window, 1024)
    return min(clamped, hard_cap) if hard_cap is not None else clamped


def estimate_text_tokens(text: str) -> int:
    """Zero-dependency conservative token estimator (no tiktoken).

    Counts non-ASCII / CJK chars at 1.5 tokens and ASCII chars at 0.25 tokens (4 chars/token).
    """
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_cnt = len(text) - non_ascii
    return math.ceil(non_ascii * 1.5 + ascii_cnt * 0.25)


def estimate_message_tokens(message: ChatMessage) -> int:
    """Estimate tokens for one ChatMessage including tool call names and arguments."""
    total = 4  # fixed per-message framing overhead
    if message.content:
        total += estimate_text_tokens(message.content)
    if message.reasoning_content:
        total += estimate_text_tokens(message.reasoning_content)
    for tc in message.tool_calls:
        total += 6 + estimate_text_tokens(tc.name) + estimate_text_tokens(tc.arguments)
    return total


def estimate_messages_tokens(messages: Sequence[ChatMessage]) -> int:
    """Estimate total prompt tokens for a message list."""
    return sum(estimate_message_tokens(msg) for msg in messages)


def current_prompt_tokens(
    messages: Sequence[ChatMessage],
    *,
    last_measured_prompt_tokens: int | None,
    messages_at_last_measurement: int = 0,
) -> int:
    """Prefer latest real usage.prompt_tokens plus incremental delta; fallback to estimator."""
    if last_measured_prompt_tokens is not None and 0 < messages_at_last_measurement <= len(
        messages
    ):
        delta = estimate_messages_tokens(messages[messages_at_last_measurement:])
        return last_measured_prompt_tokens + delta
    return estimate_messages_tokens(messages)


def truncate_cell_value(value: Any, *, max_chars: int = MAX_TOOL_CELL_CHARS) -> Any:
    """Truncate oversized string cell values to at most max_chars characters."""
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value
        return value[: max(max_chars - 3, 1)] + "..."
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if len(text) <= max_chars:
        return text
    return text[: max(max_chars - 3, 1)] + "..."


def truncate_rows_preview(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int = MAX_TOOL_PREVIEW_ROWS,
    max_cell_chars: int = MAX_TOOL_CELL_CHARS,
) -> tuple[list[dict[str, Any]], bool]:
    """Keep at most max_rows rows and truncate every cell to <= max_cell_chars."""
    truncated = len(rows) > max_rows
    preview: list[dict[str, Any]] = []
    for row in rows[:max_rows]:
        preview.append(
            {str(k): truncate_cell_value(v, max_chars=max_cell_chars) for k, v in row.items()}
        )
    return preview, truncated


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def truncate_tool_payload(
    payload: Mapping[str, Any],
    *,
    max_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> str:
    """Serialize a tool payload into compact JSON strictly bounded by max_chars."""
    data: dict[str, Any] = dict(payload)
    encoded = _compact_json(data)
    if len(encoded) <= max_chars:
        return encoded

    # Progressively shrink bulky optional fields first while preserving core schema/rules.
    droppable_keys = frozenset({"verified_queries", "fallback_join_paths", "catalog"})
    shrink_order = (
        "verified_queries",
        "catalog",
        "fallback_join_paths",
        "preview_display_rows",
        "preview_rows",
        "rows",
        "display_rows",
        "joins",
        "value_anchors",
        "metrics",
        "tables",
    )
    for key in shrink_order:
        if len(encoded) <= max_chars:
            break
        val = data.get(key)
        if isinstance(val, list) and val:
            min_len = 0 if key in droppable_keys else 1
            while len(val) > min_len and len(encoded) > max_chars:
                val = val[: len(val) // 2]
                if not val and key in droppable_keys:
                    data.pop(key, None)
                else:
                    data[key] = val
                data["truncated"] = True
                encoded = _compact_json(data)
        elif key == "catalog" and isinstance(val, Mapping):
            data.pop(key, None)
            data["truncated"] = True
            encoded = _compact_json(data)

    if len(encoded) <= max_chars:
        return encoded

    # Final hard cap guaranteed to produce valid JSON strictly <= max_chars.
    prefix_budget = max(max_chars - 120, 16)
    while prefix_budget > 0:
        fallback = {
            "status": data.get("status", "ok"),
            "truncated": True,
            "summary": encoded[:prefix_budget] + "...",
        }
        final_str = _compact_json(fallback)
        if len(final_str) <= max_chars:
            return final_str
        overflow = len(final_str) - max_chars
        prefix_budget = max(0, prefix_budget - max(overflow, 32))
    return _compact_json({"status": data.get("status", "ok"), "truncated": True})


def prune_old_tool_outputs(
    messages: Sequence[ChatMessage],
    *,
    effective_limit: int,
    estimated_tokens: int,
    prune_ratio: float = LEVEL1_PRUNE_RATIO,
    protected_tool_call_ids: frozenset[str] = frozenset(),
    fold_summaries: Mapping[str, str] | None = None,
) -> tuple[list[ChatMessage], bool]:
    """Level-1 (~60%) zero-cost pruning folding old large tool outputs into 1-line pointers.

    Always protects:
    - system / user / assistant messages
    - the latest retrieve_context / expand_table output (active rules & schema)
    - the latest run_warehouse_sql output (latest DataObject summary)
    - any tool_call_id listed in protected_tool_call_ids
    - tool messages belonging to the most recent assistant tool-calling turn
    """
    threshold = int(effective_limit * prune_ratio)
    result = list(messages)
    if estimated_tokens < threshold:
        return result, False

    protected_indices: set[int] = set()

    # Protect the latest retrieve_context (rules/metrics), latest expand_table, and latest SQL.
    latest_retrieve_idx: int | None = None
    latest_expand_idx: int | None = None
    latest_sql_idx: int | None = None
    for idx, msg in enumerate(result):
        if msg.role != "tool":
            continue
        if msg.tool_call_id and msg.tool_call_id in protected_tool_call_ids:
            protected_indices.add(idx)
        if msg.name == "ask_user":
            protected_indices.add(idx)
        elif msg.name == "retrieve_context":
            latest_retrieve_idx = idx
        elif msg.name == "expand_table":
            latest_expand_idx = idx
        elif msg.name in ("run_warehouse_sql", "run_duckdb_sql"):
            latest_sql_idx = idx
    if latest_retrieve_idx is not None:
        protected_indices.add(latest_retrieve_idx)
    if latest_expand_idx is not None:
        protected_indices.add(latest_expand_idx)
    if latest_sql_idx is not None:
        protected_indices.add(latest_sql_idx)

    # Protect tool receipts belonging to the most recent assistant turn with tool_calls.
    last_tc_assistant_idx: int | None = None
    for idx in range(len(result) - 1, -1, -1):
        if result[idx].role == "assistant" and result[idx].tool_calls:
            last_tc_assistant_idx = idx
            break
    if last_tc_assistant_idx is not None:
        for idx in range(last_tc_assistant_idx + 1, len(result)):
            if result[idx].role == "tool":
                protected_indices.add(idx)
            else:
                break

    summaries = fold_summaries or {}
    current_tokens = estimated_tokens
    pruned = False

    for idx, msg in enumerate(result):
        if current_tokens < threshold:
            break
        if msg.role != "tool" or idx in protected_indices:
            continue
        content = msg.content or ""
        if len(content) <= _MIN_FOLDABLE_TOOL_CHARS or content.startswith("[已折叠:"):
            continue
        pointer = (
            summaries.get(msg.tool_call_id or "")
            or f"[已折叠: 历史工具 {msg.name or 'tool'} 输出（原 {len(content)} 字符）]"
        )
        old_tokens = estimate_text_tokens(content)
        new_tokens = estimate_text_tokens(pointer)
        if new_tokens >= old_tokens:
            continue
        result[idx] = ChatMessage(
            role="tool",
            content=pointer,
            tool_call_id=msg.tool_call_id,
            name=msg.name,
        )
        current_tokens = max(0, current_tokens - (old_tokens - new_tokens))
        pruned = True

    return result, pruned


def format_active_objects_manifest(
    active_objects: Sequence[DataObjectMeta],
    *,
    scope_drifted: bool = False,
) -> str:
    """Render a compact deterministic manifest of active DataObjects for trailing turn context."""
    lines: list[str] = []
    if scope_drifted:
        lines.append(
            "- 注意：当前请求权限范围（AccessScope）与此前会话不一致，"
            "历史产出的旧 DataObject 已禁止复用，请按当前权限重新调用 `run_warehouse_sql` 查询。"
        )
    if active_objects:
        for obj in active_objects:
            cols_preview = ", ".join(
                f"{c.key}({c.display_name}"
                + (f",{c.additivity}" if c.additivity else "")
                + (f",{c.semantic_role}" if c.semantic_role else "")
                + ")"
                for c in obj.columns[:12]
            )
            if len(obj.columns) > 12:
                cols_preview += f" 等共{len(obj.columns)}列"
            parents = f", parents={','.join(obj.parent_obj_ids)}" if obj.parent_obj_ids else ""
            trunc = ", 已截断(禁DuckDB)" if obj.is_truncated else ""
            lines.append(
                f"- `{obj.obj_id}` [{obj.source_kind}, {obj.row_count}行, {obj.lane}标"
                f"{trunc}{parents}]: {cols_preview}"
            )
    if not lines:
        return ""
    header = "## 当前会话有效数据对象清单（可直接供 `run_duckdb_sql` 或可视化复用）"
    return f"{header}\n" + "\n".join(lines)


_FAST_MODE_TURN_GUIDANCE = (
    "## 快速问数模式（本轮已开启）\n"
    "- 聚焦提问核心维度、指标与日期区间，尽量用 1~2 条精准 SQL 完成查数，"
    "避免无意义的重复探测或多余附表查询。"
)

_DEEP_MODE_TURN_GUIDANCE = (
    "## 深度分析模式（本轮已开启）\n"
    "- 允许围绕核心问题分步下钻、跨维度对比、使用 DuckDB 交叉计算与拆解原因，"
    "确保每一条分析结论均有工具查询或计算结果支撑。\n"
    "- 严禁把缺乏对照组的相关性硬说成唯一因果：无法直接验证的外部猜想必须明确标注为"
    "「待核实线索」，并严格提示业务规则中的成熟期/水位线与过滤口径约束。"
)

_ASK_USER_TURN_GUIDANCE = (
    "## 大纲确认与澄清工具（`ask_user`）\n"
    "- 若用户提问高度开放（如复杂异动复盘、开放式专题报告）或存在关键分析方向/口径歧义，"
    "可先快速检索摸清可用表与规则，再调用一次 `ask_user` 给出 3~4 点分析大纲与快捷选项"
    "暂停等待确认。\n"
    "- 若提问中的指标、维度、范围与日期已清晰明确，请直接执行分析，无需无谓暂停；"
    "单轮最多暂停 1 次。"
)

_AUTONOMOUS_VISUALIZATION_GUIDANCE = (
    "## 可视化报告输出（由你自主决定是否调用 `render_report_block`）\n"
    "- **克制原则**：闲聊、概念解释、拒答或仅返回单个数字/1 行简单结论时，**不要**调用 "
    "`render_report_block`，直接给出简洁准确的文字回答即可。\n"
    "- **出图时机**：涉及时间趋势、多维度对比、明确要求画图/出报告或深度分析报告时，"
    "在获取数据对象后优先通过一次 `render_report_block(blocks=[...])` 批量提交"
    "完整报告块（支持 `kpi`、`chart`、`table`），再输出简洁精准的中文分析结论。\n"
    "- 若上方有效数据对象清单中已有满足当前可视化需求的 `obj_*`，可直接绑定该 `obj_id` "
    "生成报告块，无需重复查询数仓。\n"
    "- 严格遵守纯数据契约与图表资格红线：`kpi` 指标必须绑定 `(obj_id, column_key, row_index)` "
    "严禁手填静态数值；`chart_spec` 严禁包含任何 JS 表达式；不可加指标（`non_additive`）"
    "禁止使用 `pie`/`donut`/`stacked_bar`/`stacked_area`；半可加指标（`semi_additive`）"
    "沿时间轴禁止堆叠/饼图；含负值或已截断结果表禁止使用 `pie`/`donut`；"
    "`line`/`area`/`stacked_area` 要求 X 轴为时间列（`temporal`）。"
)

_FORCED_VISUALIZATION_GUIDANCE = (
    "## 显式可视化转换请求\n"
    "- 用户当前显式要求将数据转为可视化报告，请优先复用上方已有有效 `obj_*` 调用一次 "
    "`render_report_block(blocks=[...])` 输出最合适的图表/KPI/交互表块。"
)


def build_turn_context_message(
    active_objects: Sequence[DataObjectMeta],
    *,
    scope_drifted: bool = False,
    enable_visualization: bool = False,
    mode: ExecutionMode = "fast",
    allow_ask_user: bool = False,
    force_visualization: bool = False,
) -> str:
    """Build trailing turn-context content without mutating messages[0]."""
    sections: list[str] = []
    manifest = format_active_objects_manifest(active_objects, scope_drifted=scope_drifted)
    if manifest:
        sections.append(manifest)
    sections.append(_DEEP_MODE_TURN_GUIDANCE if mode == "deep" else _FAST_MODE_TURN_GUIDANCE)
    if allow_ask_user:
        sections.append(_ASK_USER_TURN_GUIDANCE)
    if enable_visualization:
        sections.append(_AUTONOMOUS_VISUALIZATION_GUIDANCE)
        if force_visualization:
            sections.append(_FORCED_VISUALIZATION_GUIDANCE)
    return ACTIVE_OBJECTS_MANIFEST_PREFIX + "\n\n".join(sections)


def _is_real_user_turn(msg: ChatMessage) -> bool:
    if msg.role != "user":
        return False
    content = (msg.content or "").lstrip()
    if content.startswith(ROLLING_SUMMARY_PREFIX):
        return False
    if content.startswith(ACTIVE_OBJECTS_MANIFEST_PREFIX):
        return False
    if content.startswith("数字溯源核查未通过："):
        return False
    if content.startswith(JUDGE_REVISION_PREFIX):
        return False
    return True


def split_messages_for_level2_compression(
    messages: Sequence[ChatMessage],
    *,
    keep_recent_turns: int = 2,
) -> tuple[ChatMessage, list[ChatMessage], list[ChatMessage]] | None:
    """Split messages into (system_head, middle_to_summarize, tail_recent_turns).

    Never splits an assistant(tool_calls) / role='tool' pair because tail always starts on
    a real role='user' turn boundary. Returns None if <= keep_recent_turns real turns exist.
    """
    if len(messages) < 4 or messages[0].role != "system":
        return None
    user_starts = [idx for idx in range(1, len(messages)) if _is_real_user_turn(messages[idx])]
    if len(user_starts) <= keep_recent_turns:
        return None

    tail_start = user_starts[-keep_recent_turns]
    middle: list[ChatMessage] = []
    idx = 1
    while idx < tail_start:
        msg = messages[idx]
        msg_content = (msg.content or "").lstrip()
        if msg.role == "user" and (
            msg_content.startswith(ROLLING_SUMMARY_PREFIX)
            or msg_content.startswith(ACTIVE_OBJECTS_MANIFEST_PREFIX)
        ):
            # Skip prior synthetic summary / turn-manifest block + its short assistant ack.
            idx += 1
            if (
                idx < tail_start
                and messages[idx].role == "assistant"
                and not messages[idx].tool_calls
            ):
                idx += 1
            continue
        middle.append(msg)
        idx += 1

    if not middle:
        return None
    return messages[0], middle, list(messages[tail_start:])


def _render_turns_for_summarizer(messages: Sequence[ChatMessage]) -> str:
    lines: list[str] = []
    for msg in messages:
        if msg.role == "user":
            lines.append(f"[用户] {(msg.content or '').strip()}")
        elif msg.role == "assistant":
            if msg.tool_calls:
                calls = ", ".join(f"{tc.name}({tc.arguments[:160]})" for tc in msg.tool_calls)
                lines.append(f"[助手调用工具] {calls}")
            if msg.content:
                lines.append(f"[助手回复] {msg.content.strip()[:600]}")
        elif msg.role == "tool":
            snippet = (msg.content or "").strip()[:400]
            lines.append(f"[工具回执:{msg.name or 'tool'}] {snippet}")
    return "\n".join(lines)


async def maybe_compress_context_level2(
    messages: Sequence[ChatMessage],
    *,
    router: ModelRouter,
    effective_limit: int,
    estimated_tokens: int,
    prior_summary: str | None = None,
    compress_ratio: float = LEVEL2_COMPRESS_RATIO,
    keep_recent_turns: int = 2,
) -> tuple[list[ChatMessage], str | None, bool]:
    """Level-2 (~80%) Fast rolling context summarization with strict fail-open guarantee."""
    threshold = int(effective_limit * compress_ratio)
    if estimated_tokens < threshold:
        return list(messages), prior_summary, False

    split = split_messages_for_level2_compression(messages, keep_recent_turns=keep_recent_turns)
    if split is None:
        return list(messages), prior_summary, False

    head_system, middle, tail = split
    transcript = _render_turns_for_summarizer(middle)
    prior_block = (
        f"## 既有滚动摘要\n{prior_summary.strip()}\n\n"
        if prior_summary and prior_summary.strip()
        else ""
    )
    prompt = (
        "请将以下历史多轮问数对话合并压缩为结构化滚动摘要（总字数不超过 800 字）。\n"
        "硬性约束：\n"
        "1. 严禁编造任何未出现过的业务数字、表名、列名或指标值。\n"
        "2. 保留确切的 obj_id、table_ref、指标代号、已确认口径与踩坑原因。\n"
        "3. 严格按以下 5 个固定标题输出：\n"
        "### 用户核心目标与偏好\n"
        "### 已确认业务口径与表/字段\n"
        "### 已产出数据对象引用\n"
        "### 已验证结论与踩过的坑\n"
        "### 待续事项\n\n"
        f"{prior_block}## 待压缩历史回合\n{transcript}"
    )

    try:
        # Leave max_tokens unset so thinking-capable fast models are not truncated mid-thought.
        resp = await router.complete(
            "fast",
            [
                ChatMessage(
                    role="system",
                    content="你是严谨的数据分析会话摘要器，只提炼客观事实，严禁编造数字。",
                ),
                ChatMessage(role="user", content=prompt),
            ],
            temperature=0.0,
        )
        summary_text = (resp.message.content or "").strip()
        if not summary_text:
            logger.warning("budget.l2_compression_skipped", reason="empty_content")
            return list(messages), prior_summary, False
    except Exception as exc:
        logger.warning("budget.l2_compression_skipped", reason="llm_error", error=str(exc))
        return list(messages), prior_summary, False

    # Keep messages[0] byte-identical to protect LLM Prompt Cache prefix.
    compressed = [
        head_system,
        ChatMessage(role="user", content=f"{ROLLING_SUMMARY_PREFIX}\n{summary_text}"),
        ChatMessage(
            role="assistant",
            content="收到，我已同步早期对话摘要。",
        ),
        *tail,
    ]
    return compressed, summary_text, True
