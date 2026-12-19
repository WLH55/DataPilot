"""Fixed seven business-agnostic atomic tools, lineage guards, and preference safety rules."""

from __future__ import annotations

import json
import math
import re
import time
import unicodedata
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from datapilot.agent.state import (
    AskUserPayload,
    ChartBlockPayload,
    ProtectedWorkingMemory,
    SqlEventDecision,
    SqlExecutionEventPayload,
    ToolRuntimeDeps,
)
from datapilot.core.contracts import (
    Additivity,
    ChartEncodings,
    ChartSpec,
    ChartType,
    DataObjectMeta,
    SafeNote,
    SafeText,
    validate_chart_eligibility,
)
from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.policy import HarnessPolicy
from datapilot.core.security import NonEmptyId, UserContext
from datapilot.data.guardrails.models import GuardrailContext, TableGuardrailSpec
from datapilot.memory.models import (
    LineageRecord,
    LineageStatus,
    PreferenceScope,
    PreferenceStatus,
    ensure_aware_datetime,
)
from datapilot.memory.preferences import validate_preference_key
from datapilot.observability.audit import SqlAuditRecord
from datapilot.semantic.models import RetrievedContext, SemanticMetric, TableCatalogEntry
from datapilot.semantic.skills import SkillDefinition, SkillKind

type ToolErrorKind = Literal["none", "invalid_args", "recoverable", "fail_closed"]

ALL_ATOMIC_TOOLS: tuple[str, ...] = (
    "retrieve_context",
    "load_skill",
    "run_warehouse_sql",
    "run_duckdb_sql",
    "render_report_block",
    "ask_user",
    "propose_memory",
)
ALLOWED_PREFERENCE_PREFIXES: tuple[str, ...] = ("display.", "report.", "filter.", "format.")
MAX_PREFERENCE_STRING_LEN: int = 120
MAX_PREFERENCE_LIST_LEN: int = 10
MAX_PREFERENCE_DESCRIPTION_LEN: int = 240

_PREF_SQL_OR_OVERRIDE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:SELECT|FROM|WHERE|JOIN|UNION|HAVING|GROUP\s+BY|ORDER\s+BY|"
        r"DELETE|UPDATE|INSERT|DROP|ALTER|CASE\s+WHEN)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:SUM|AVG|COUNT|MIN|MAX|COALESCE|NULLIF|ROUND|CAST)\s*\(",
        re.IGNORECASE,
    ),
    re.compile(r"[/*=<>]|!=|\s[+\-]\s"),
    re.compile(r"[;\r\n]"),
    re.compile(
        r"不扣|不要扣|无需扣|不剔除|忽略退款|改口径|修改口径|口径改|口径按|"
        r"忽略权限|绕过权限|跳过权限|覆盖指标|重定义|忽略规则|跳过护栏|绕过护栏"
    ),
    re.compile(
        r"\b(?:override|bypass|redefine|formula|calculate\s+as|exclude\s+refund|"
        r"without\s+(?:deducting|refund)|"
        r"ignore\s+(?:rls|rule|rules|permission|permissions|policy|guardrail|"
        r"attribution|lag|caveat|caveats))\b",
        re.IGNORECASE,
    ),
)
_PREF_MULTI_SENTENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[。．！？!?]"),
    re.compile(r"\.\s+\S"),
    re.compile(r"[A-Za-z]{2,}\.[A-Z][a-z]"),
    re.compile(r"[，,].*[，,]"),
)
_COLLAPSE_DELIM_SPACE_RE = re.compile(r"[._\-\s]+")
_SIMPLE_COL_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _parse_iso_utc(raw: str, field_name: str) -> datetime:
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO date/datetime for {field_name}: {raw!r}") from exc
    return ensure_aware_datetime(parsed)


class RetrieveContextArgs(BaseModel):
    """Arguments for retrieve_context semantic grounding lookup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query: NonEmptyId = Field(
        ...,
        description="Natural-language query, metric, table, or entity keywords to retrieve.",
    )
    datasource_id: str | None = Field(
        default=None, description="Optional datasource ID filter for table retrieval."
    )
    start_date: str | None = Field(
        default=None,
        description="Optional ISO date/datetime window start for overlapping business events.",
    )
    end_date: str | None = Field(
        default=None,
        description="Optional ISO date/datetime window end for overlapping business events.",
    )
    table_limit: int = Field(default=6, ge=1, le=20)
    metric_limit: int = Field(default=5, ge=1, le=20)
    term_limit: int = Field(default=5, ge=1, le=20)
    fewshot_limit: int = Field(default=3, ge=0, le=10)

    @field_validator("datasource_id", "start_date", "end_date")
    @classmethod
    def _clean_optional_text(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @model_validator(mode="after")
    def _validate_date_window(self) -> RetrieveContextArgs:
        if (self.start_date is None) != (self.end_date is None):
            raise ValueError("start_date and end_date must be provided together.")
        if self.start_date is not None and self.end_date is not None:
            start_dt = _parse_iso_utc(self.start_date, "start_date")
            end_dt = _parse_iso_utc(self.end_date, "end_date")
            if end_dt < start_dt:
                raise ValueError("end_date must not precede start_date.")
        return self

    def resolved_date_range(self) -> tuple[datetime, datetime] | None:
        if self.start_date is None or self.end_date is None:
            return None
        return (
            _parse_iso_utc(self.start_date, "start_date"),
            _parse_iso_utc(self.end_date, "end_date"),
        )


class LoadSkillArgs(BaseModel):
    """Arguments for load_skill pure-data chart template or analysis SOP lookup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skill_key: NonEmptyId = Field(
        ..., description="Unique skill_key from the pure-data skill catalog."
    )


class RunWarehouseSqlArgs(BaseModel):
    """Arguments for run_warehouse_sql guarded read-only warehouse execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: NonEmptyId = Field(
        ..., description="Single read-only SELECT or WITH SQL query against authorized tables."
    )
    datasource_id: str | None = Field(
        default=None, description="Optional target datasource ID; defaults to runtime default."
    )
    obj_id: str | None = Field(
        default=None, description="Optional explicit output DataObject identifier."
    )
    replaces_obj_id: str | None = Field(
        default=None,
        description=(
            "Optional prior DataObject ID replaced by this query; cascades staleness "
            "to that object and its downstream dependents while keeping unrelated branches active."
        ),
    )
    max_rows: int = Field(default=10_000, ge=1, le=100_000)
    column_additivity: dict[str, Additivity] | None = Field(
        default=None, description="Optional additivity overrides for computed output columns."
    )

    @field_validator("datasource_id", "obj_id", "replaces_obj_id")
    @classmethod
    def _clean_optional_ids(cls, value: str | None) -> str | None:
        return _strip_optional(value)


class RunDuckdbSqlArgs(BaseModel):
    """Arguments for run_duckdb_sql stateless secondary analytics over active DataObjects."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: NonEmptyId = Field(
        ...,
        description="Read-only DuckDB SELECT or WITH query referencing active input_obj_ids.",
    )
    input_obj_ids: tuple[NonEmptyId, ...] = Field(
        ...,
        min_length=1,
        description="Active DataObject IDs registered as read-only tables in DuckDB.",
    )
    output_obj_id: str | None = Field(
        default=None, description="Optional explicit output DataObject identifier."
    )
    replaces_obj_id: str | None = Field(
        default=None,
        description=(
            "Optional prior DataObject ID replaced by this recomputation; cascades staleness "
            "to that object and its downstream dependents."
        ),
    )
    column_additivity: dict[str, Additivity] | None = Field(
        default=None, description="Optional additivity declarations for computed output columns."
    )

    @field_validator("output_obj_id", "replaces_obj_id")
    @classmethod
    def _clean_optional_ids(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @field_validator("input_obj_ids")
    @classmethod
    def _dedup_input_obj_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value))


class RenderReportBlockArgs(BaseModel):
    """Arguments for render_report_block validated pure-data ChartSpec output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    obj_id: SafeText = Field(..., description="Active DataObject ID providing the dataset.")
    chart_type: ChartType = Field(
        ..., description="Target chart type from the 12 governed ChartType values."
    )
    title: SafeText = Field(..., description="Pure-text chart title (no executable scripts).")
    encodings: ChartEncodings = Field(
        ..., description="Axis and series column bindings (x, y, y2, series)."
    )
    template_id: SafeText | None = Field(
        default=None, description="Optional pure-data chart template skill_key."
    )
    note: SafeNote | None = Field(default=None, description="Optional pure-text footnote.")
    caption: SafeNote = Field(default="", description="Optional pure-text block caption.")


class AskUserArgs(BaseModel):
    """Arguments for ask_user human-in-the-loop clarification interrupt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    question: NonEmptyId = Field(..., description="Clarification question for the user.")
    options: tuple[str, ...] = Field(
        default=(), description="Optional candidate options for the user to choose from."
    )
    reason: str = Field(default="", description="Brief explanation of why clarification is needed.")


class ProposeMemoryArgs(BaseModel):
    """Arguments for propose_memory explicit-confirmation preference proposal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preference_key: NonEmptyId = Field(
        ...,
        description=(
            "Preference key strictly under display., report., filter., or format. namespaces."
        ),
    )
    preference_value: Any = Field(
        ...,
        description=(
            "Scalar (str, int, float, bool) or list of <= 10 scalars (strings <= 120 chars; "
            "no SQL, formulas, or metric/rule override prose)."
        ),
    )
    scope: PreferenceScope = Field(
        default=PreferenceScope.USER,
        description="Preference scope: 'user' or 'department'.",
    )
    description: str = Field(
        default="", description="Short human-readable description of the preference."
    )


TOOL_ARG_MODELS: dict[str, type[BaseModel]] = {
    "retrieve_context": RetrieveContextArgs,
    "load_skill": LoadSkillArgs,
    "run_warehouse_sql": RunWarehouseSqlArgs,
    "run_duckdb_sql": RunDuckdbSqlArgs,
    "render_report_block": RenderReportBlockArgs,
    "ask_user": AskUserArgs,
    "propose_memory": ProposeMemoryArgs,
}

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "retrieve_context": (
        "Retrieve governed tables, columns, certified metrics, business rules, overlapping "
        "events, value anchors, and few-shots from the semantic catalog."
    ),
    "load_skill": (
        "Load a pure-data chart template or (in deep mode) analysis SOP skill from SkillRegistry."
    ),
    "run_warehouse_sql": (
        "Execute one guarded read-only SELECT/WITH SQL query against a warehouse datasource "
        "and materialize the result as an immutable Parquet DataObject."
    ),
    "run_duckdb_sql": (
        "Execute stateless read-only DuckDB SQL over active session DataObjects for joins, "
        "ratios, or secondary analytics and materialize a new DataObject."
    ),
    "render_report_block": (
        "Validate and emit a pure-data ChartSpec bound to an active DataObject, returning "
        "all eligible_chart_types for 0ms UI chart switching."
    ),
    "ask_user": (
        "Pause the turn and request clarification or disambiguation from the user before "
        "proceeding."
    ),
    "propose_memory": (
        "Propose a display, report, filter, or format preference draft (status='proposed') "
        "awaiting explicit user confirmation; never overrides certified metrics or security rules."
    ),
}


def _inline_json_refs(node: Any, defs: Mapping[str, Any]) -> Any:
    if isinstance(node, list):
        return [_inline_json_refs(item, defs) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        def_name = ref.removeprefix("#/$defs/")
        if def_name in defs:
            resolved = _inline_json_refs(defs[def_name], defs)
            if isinstance(resolved, dict):
                merged = dict(resolved)
                for key, val in node.items():
                    if key != "$ref":
                        merged[key] = _inline_json_refs(val, defs)
                return merged
    return {key: _inline_json_refs(val, defs) for key, val in node.items() if key != "$defs"}


def build_openai_tool_schemas(
    active_tools: Sequence[str] = ALL_ATOMIC_TOOLS,
) -> list[dict[str, Any]]:
    """Build self-contained OpenAI function-calling tool schemas from Pydantic v2 models."""
    schemas: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool_name in active_tools:
        if tool_name not in TOOL_ARG_MODELS:
            raise ValueError(f"Unknown atomic tool: {tool_name!r}")
        if tool_name in seen:
            continue
        seen.add(tool_name)
        raw_schema = TOOL_ARG_MODELS[tool_name].model_json_schema()
        defs = raw_schema.get("$defs", {})
        parameters = _inline_json_refs(raw_schema, defs if isinstance(defs, Mapping) else {})
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": tool_name,
                    "description": _TOOL_DESCRIPTIONS[tool_name],
                    "parameters": parameters,
                },
            }
        )
    return schemas


def _is_valid_preference_scalar(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return bool(value.strip())
    return False


def _normalize_scan_text(text: str) -> str:
    """Apply NFKC compatibility normalization and strip Unicode format/zero-width (Cf) chars."""
    nfkc = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in nfkc if unicodedata.category(ch) != "Cf")


def _has_format_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cf" for ch in text)


def _ascii_boundary_patterns(token: str) -> tuple[str, str]:
    left = r"(?<![a-z])" if token[0].isalpha() else r"(?<![a-z0-9])"
    right = r"(?![a-z])" if token[-1].isalpha() else r"(?![a-z0-9])"
    return left, right


def _token_matches_text(
    text_lower: str, spaced_lower: str, compact_lower: str, token_lower: str
) -> bool:
    compact_token = _COLLAPSE_DELIM_SPACE_RE.sub("", token_lower)
    if len(compact_token) < 2:
        return False
    if not compact_token.isascii():
        return compact_token in compact_lower

    left_b, right_b = _ascii_boundary_patterns(compact_token)
    spaced_token = _COLLAPSE_DELIM_SPACE_RE.sub(" ", token_lower).strip()
    if len(compact_token) >= 3:
        obfuscated = r"[._\-\s]*".join(re.escape(ch) for ch in compact_token)
        if re.search(f"{left_b}{obfuscated}{right_b}", text_lower):
            return True
    else:
        if re.search(f"{left_b}{re.escape(token_lower)}{right_b}", text_lower):
            return True
    if spaced_token != token_lower and len(spaced_token) >= 2:
        if re.search(f"{left_b}{re.escape(spaced_token)}{right_b}", spaced_lower):
            return True
    return False


def _find_certified_metric_collision(
    texts: Sequence[str], certified_metrics: Sequence[SemanticMetric]
) -> tuple[str, str] | None:
    prepared: list[tuple[str, str, str]] = []
    for raw in texts:
        if not raw:
            continue
        norm = _normalize_scan_text(raw).lower()
        spaced = _COLLAPSE_DELIM_SPACE_RE.sub(" ", norm).strip()
        compact = _COLLAPSE_DELIM_SPACE_RE.sub("", norm)
        prepared.append((norm, spaced, compact))
    if not prepared:
        return None
    for metric in certified_metrics:
        if metric.status != "certified":
            continue
        tokens = (metric.name, metric.display_name, *metric.synonyms)
        for raw_token in tokens:
            token = _normalize_scan_text(raw_token).strip().lower()
            if len(_COLLAPSE_DELIM_SPACE_RE.sub("", token)) < 2:
                continue
            for text_lower, spaced_lower, compact_lower in prepared:
                if _token_matches_text(text_lower, spaced_lower, compact_lower, token):
                    return metric.name, raw_token.strip()
    return None


def _check_preference_prose(value: str, *, check_multi_sentence: bool) -> None:
    if _has_format_control_chars(value):
        raise FailClosedError(
            "PREFERENCE_VALUE_NOT_ALLOWED",
            "Preference text must not contain hidden zero-width or Unicode format control chars.",
            details={"value": value},
        )
    scan_text = _normalize_scan_text(value)
    for pattern in _PREF_SQL_OR_OVERRIDE_PATTERNS:
        if pattern.search(scan_text):
            raise FailClosedError(
                "PREFERENCE_VALUE_NOT_ALLOWED",
                "Preference value contains disallowed SQL, formula, or rule-override pattern.",
                details={"value": value},
            )
    if check_multi_sentence:
        for pattern in _PREF_MULTI_SENTENCE_PATTERNS:
            if pattern.search(value) or pattern.search(scan_text):
                raise FailClosedError(
                    "PREFERENCE_VALUE_NOT_ALLOWED",
                    "Preference value must be a concise scalar setting, not multi-sentence prose.",
                    details={"value": value},
                )


def validate_preference_proposal(
    preference_key: str,
    preference_value: Any,
    *,
    description: str = "",
    certified_metrics: Sequence[SemanticMetric] = (),
) -> tuple[str, Any, str]:
    """Validate preference key allowlist, scalar bounds, prose guards, and metric collisions."""
    try:
        normalized_key = validate_preference_key(preference_key)
    except ValueError as exc:
        raise FailClosedError("INVALID_PREFERENCE_KEY", str(exc)) from exc

    if not normalized_key.startswith(ALLOWED_PREFERENCE_PREFIXES):
        raise FailClosedError(
            "PREFERENCE_NAMESPACE_NOT_ALLOWED",
            f"Preference key '{normalized_key}' must start with one of "
            f"{', '.join(ALLOWED_PREFERENCE_PREFIXES)}.",
            details={
                "preference_key": normalized_key,
                "allowed_prefixes": list(ALLOWED_PREFERENCE_PREFIXES),
            },
        )

    strings_to_check: list[str] = []
    if isinstance(preference_value, (list, tuple)):
        if len(preference_value) > MAX_PREFERENCE_LIST_LEN:
            raise FailClosedError(
                "PREFERENCE_VALUE_NOT_ALLOWED",
                f"Preference list length ({len(preference_value)}) exceeds limit "
                f"({MAX_PREFERENCE_LIST_LEN}).",
                details={"preference_key": normalized_key, "length": len(preference_value)},
            )
        normalized_items: list[str | int | float | bool] = []
        for item in preference_value:
            if not _is_valid_preference_scalar(item):
                raise FailClosedError(
                    "PREFERENCE_VALUE_NOT_ALLOWED",
                    "Preference list elements must be non-empty finite scalars "
                    "(str, int, float, or bool).",
                    details={"preference_key": normalized_key},
                )
            if isinstance(item, str):
                cleaned_item = item.strip()
                normalized_items.append(cleaned_item)
                strings_to_check.append(cleaned_item)
            else:
                normalized_items.append(item)
        normalized_value: Any = normalized_items
    elif _is_valid_preference_scalar(preference_value):
        if isinstance(preference_value, str):
            cleaned_val = preference_value.strip()
            normalized_value = cleaned_val
            strings_to_check.append(cleaned_val)
        else:
            normalized_value = preference_value
    else:
        raise FailClosedError(
            "PREFERENCE_VALUE_NOT_ALLOWED",
            "Preference value must be a finite scalar (str, int, float, bool) "
            f"or list of <= {MAX_PREFERENCE_LIST_LEN} scalars.",
            details={"preference_key": normalized_key},
        )

    clean_description = description.strip()
    collision = _find_certified_metric_collision(
        [normalized_key, *strings_to_check, clean_description], certified_metrics
    )
    if collision is not None:
        metric_name, matched_token = collision
        raise FailClosedError(
            "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC",
            f"Preference proposal references certified metric '{metric_name}' "
            f"(matched '{matched_token}') and cannot override governed enterprise definitions.",
            details={
                "preference_key": normalized_key,
                "metric_name": metric_name,
                "matched_token": matched_token,
            },
        )

    for text_val in strings_to_check:
        if len(text_val) > MAX_PREFERENCE_STRING_LEN:
            raise FailClosedError(
                "PREFERENCE_VALUE_NOT_ALLOWED",
                f"Preference string length ({len(text_val)}) exceeds maximum "
                f"({MAX_PREFERENCE_STRING_LEN} chars).",
                details={"preference_key": normalized_key, "length": len(text_val)},
            )
        _check_preference_prose(text_val, check_multi_sentence=True)

    if len(clean_description) > MAX_PREFERENCE_DESCRIPTION_LEN:
        raise FailClosedError(
            "PREFERENCE_VALUE_NOT_ALLOWED",
            f"Preference description length ({len(clean_description)}) exceeds maximum "
            f"({MAX_PREFERENCE_DESCRIPTION_LEN} chars).",
            details={"preference_key": normalized_key},
        )
    if clean_description:
        _check_preference_prose(clean_description, check_multi_sentence=True)

    return normalized_key, normalized_value, clean_description


class ToolExecutionOutcome(BaseModel):
    """Structured outcome produced by AgentToolExecutor.execute_tool()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: NonEmptyId
    content: str
    error_kind: ToolErrorKind = "none"
    error_code: str | None = None
    error_message: str | None = None
    working_memory: ProtectedWorkingMemory
    sql_event: SqlExecutionEventPayload | None = None
    chart_block: ChartBlockPayload | None = None
    loaded_skill: SkillDefinition | None = None
    interrupt_payload: dict[str, Any] | None = None
    proposed_preference_id: str | None = None
    invalidated_obj_ids: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.error_kind == "none"


def _error_outcome(
    tool_name: str,
    error_kind: ToolErrorKind,
    code: str,
    message: str,
    working_memory: ProtectedWorkingMemory,
    *,
    details: Mapping[str, Any] | None = None,
    sql_event: SqlExecutionEventPayload | None = None,
) -> ToolExecutionOutcome:
    return ToolExecutionOutcome(
        tool_name=tool_name,
        content=_error_content(code, message, details=details),
        error_kind=error_kind,
        error_code=code,
        error_message=message,
        working_memory=working_memory,
        sql_event=sql_event,
    )


def _dump_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _error_content(code: str, message: str, *, details: Mapping[str, Any] | None = None) -> str:
    body: dict[str, Any] = {"status": "error", "code": code, "message": message}
    if details:
        body["details"] = dict(details)
    return _dump_json(body)


def _summarize_retrieved_context(ctx: RetrievedContext) -> dict[str, Any]:
    tables_summary: list[dict[str, Any]] = []
    for tbl in ctx.tables:
        cols_summary = [
            {
                "name": col.column_name,
                "data_type": col.data_type,
                "logical_type": col.logical_type.value,
                "additivity": col.additivity.value,
                **({"is_pii": True} if col.is_pii else {}),
                **({"is_forbidden": True} if col.is_forbidden else {}),
            }
            for col in tbl.columns
        ]
        tables_summary.append(
            {
                "table_fqn": tbl.table_fqn,
                "display_name": tbl.display_name,
                "dialect": tbl.dialect,
                "table_role": tbl.table_role,
                "partition_column": tbl.partition_column,
                "columns": cols_summary,
            }
        )
    metrics_summary = [
        {
            "name": m.name,
            "display_name": m.display_name,
            "description": m.description,
            "expression": m.expression,
            "additivity": m.additivity.value,
            "unit": m.unit,
            "status": m.status,
            "routes": [
                {
                    "table_fqn": r.table_fqn,
                    "priority": r.priority,
                    "expression": r.expression,
                    "grain": list(r.grain),
                }
                for r in m.routes
            ],
        }
        for m in ctx.metrics
    ]
    rules_summary = [
        {
            "rule_key": r.rule_key,
            "name": r.name,
            "severity": r.severity,
            "rule_body": r.rule_body,
            "applies_to_tables": list(r.applies_to_tables),
            "applies_to_metrics": list(r.applies_to_metrics),
        }
        for r in ctx.rules
    ]
    events_summary = [
        {
            "event_key": e.event_key,
            "title": e.title,
            "description": e.description,
            "start_time": e.start_time.isoformat(),
            "end_time": e.end_time.isoformat() if e.end_time else None,
            "affected_tables": list(e.affected_tables),
            "affected_metrics": list(e.affected_metrics),
        }
        for e in ctx.events
    ]
    anchors_summary = [
        {
            "table_fqn": a.table_fqn,
            "column_name": a.column_name,
            "raw_value": a.raw_value,
            "display_label": a.display_label,
        }
        for a in ctx.value_anchors
    ]
    terms_summary = [
        {
            "name": t.name,
            "display_name": t.display_name,
            "description": t.description,
            "related_tables": list(t.related_tables),
            "related_columns": list(t.related_columns),
        }
        for t in ctx.terms
    ]
    fewshots_summary = [
        {
            "question": s.question,
            "sql": s.sql,
            "dialect": s.dialect,
            "notes": s.notes,
        }
        for s in ctx.fewshots
    ]
    return {
        "status": "ok",
        "tables": tables_summary,
        "terms": terms_summary,
        "metrics": metrics_summary,
        "rules": rules_summary,
        "events": events_summary,
        "value_anchors": anchors_summary,
        "fewshots": fewshots_summary,
        "catalog_directory": list(ctx.catalog_directory),
    }


def _merge_lineage_records(
    working_memory: ProtectedWorkingMemory, records: Sequence[LineageRecord]
) -> ProtectedWorkingMemory:
    objects_by_id: dict[str, DataObjectMeta] = {
        obj.obj_id: obj for obj in working_memory.data_objects
    }
    statuses = dict(working_memory.lineage_statuses)
    reasons = dict(working_memory.lineage_stale_reasons)
    for rec in records:
        obj_id = rec.meta.obj_id
        objects_by_id[obj_id] = rec.meta
        statuses[obj_id] = rec.status
        if rec.status is LineageStatus.ACTIVE:
            reasons.pop(obj_id, None)
        elif rec.stale_reason is not None:
            reasons[obj_id] = rec.stale_reason
    return working_memory.model_copy(
        update={
            "data_objects": tuple(objects_by_id.values()),
            "lineage_statuses": statuses,
            "lineage_stale_reasons": reasons,
        }
    )


def _apply_local_invalidation(
    working_memory: ProtectedWorkingMemory, changed_obj_id: str
) -> tuple[ProtectedWorkingMemory, tuple[str, ...]]:
    dependents: dict[str, list[str]] = defaultdict(list)
    existing_ids = {obj.obj_id for obj in working_memory.data_objects}
    for obj in working_memory.data_objects:
        for upstream in obj.upstream_ids:
            dependents[upstream].append(obj.obj_id)

    statuses = dict(working_memory.lineage_statuses)
    reasons = dict(working_memory.lineage_stale_reasons)
    invalidated: list[str] = []
    queue: deque[str] = deque([changed_obj_id])
    visited: set[str] = {changed_obj_id}
    if changed_obj_id in existing_ids:
        statuses[changed_obj_id] = LineageStatus.STALE
        reasons[changed_obj_id] = "modified"
        invalidated.append(changed_obj_id)

    while queue:
        src = queue.popleft()
        for child in dependents.get(src, ()):
            if child not in visited:
                visited.add(child)
                queue.append(child)
                statuses[child] = LineageStatus.STALE
                reasons[child] = f"upstream_stale:{src}"
                invalidated.append(child)

    updated = working_memory.model_copy(
        update={"lineage_statuses": statuses, "lineage_stale_reasons": reasons}
    )
    return updated, tuple(invalidated)


def _is_table_authorized(table_fqn: str, user_context: UserContext) -> bool:
    normalized = table_fqn.strip().lower()
    if not normalized:
        return False
    if user_context.get_table_grant(normalized) is not None:
        return True
    parts = normalized.split(".")
    return len(parts) == 2 and user_context.get_table_grant(parts[1]) is not None


def _build_guardrail_context(
    working_memory: ProtectedWorkingMemory,
    user_context: UserContext,
    dialect: str,
    *,
    extra_specs: Mapping[str, TableGuardrailSpec] | None = None,
) -> GuardrailContext:
    visible_tables = frozenset(
        name.strip().lower()
        for name in (*working_memory.visible_tables, *(t.table_fqn for t in working_memory.tables))
        if name.strip() and _is_table_authorized(name, user_context)
    )
    synthesized_specs: dict[str, TableGuardrailSpec] = {
        tbl.table_fqn: tbl.to_guardrail_spec()
        for tbl in working_memory.tables
        if _is_table_authorized(tbl.table_fqn, user_context)
    }
    authorized_wm_specs = {
        fqn: spec
        for fqn, spec in working_memory.table_specs.items()
        if _is_table_authorized(fqn, user_context)
    }
    merged_specs: dict[str, TableGuardrailSpec] = {
        **synthesized_specs,
        **(dict(extra_specs) if extra_specs else {}),
        **authorized_wm_specs,
    }
    return GuardrailContext(
        dialect=dialect,
        user_context=user_context,
        visible_tables=visible_tables,
        table_specs=merged_specs,
        semantic_version=working_memory.semantic_version,
    )


def _extract_error_tables(exc: DataPilotError) -> list[str]:
    table = exc.details.get("table")
    return [str(table)] if table else []


class AgentToolExecutor:
    """Executes the fixed seven atomic tools with lineage, audit, and fail-closed guards."""

    def __init__(self, deps: ToolRuntimeDeps) -> None:
        self._deps = deps

    @property
    def deps(self) -> ToolRuntimeDeps:
        return self._deps

    async def execute_tool(
        self,
        *,
        tool_name: str,
        arguments: str | Mapping[str, Any],
        user_context: UserContext,
        policy: HarnessPolicy,
        session_id: str,
        trace_id: str,
        step_index: int,
        working_memory: ProtectedWorkingMemory,
        now: datetime | None = None,
    ) -> ToolExecutionOutcome:
        """Validate arguments and dispatch one atomic tool call into a structured outcome."""
        if step_index < 0:
            raise ValueError("step_index must be non-negative.")
        clean_name = tool_name.strip()
        arg_model = TOOL_ARG_MODELS.get(clean_name)
        if arg_model is None:
            return _error_outcome(
                clean_name or "unknown",
                "invalid_args",
                "UNKNOWN_TOOL",
                f"Unknown atomic tool '{tool_name}'.",
                working_memory,
            )

        raw_args, parse_error = self._parse_arguments(arguments)
        if parse_error is not None or raw_args is None:
            return _error_outcome(
                clean_name,
                "invalid_args",
                "INVALID_TOOL_ARGUMENTS",
                parse_error or "Tool arguments must be a JSON object.",
                working_memory,
            )

        try:
            parsed_args = arg_model.model_validate(raw_args)
        except ValidationError as exc:
            err_msg = "; ".join(
                f"{'.'.join(str(loc) for loc in item['loc']) or 'args'}: {item['msg']}"
                for item in exc.errors()[:3]
            )
            return _error_outcome(
                clean_name, "invalid_args", "INVALID_TOOL_ARGUMENTS", err_msg, working_memory
            )

        if isinstance(parsed_args, RetrieveContextArgs):
            return await self._handle_retrieve_context(parsed_args, user_context, working_memory)
        if isinstance(parsed_args, LoadSkillArgs):
            return await self._handle_load_skill(parsed_args, user_context, policy, working_memory)
        if isinstance(parsed_args, RunWarehouseSqlArgs):
            return await self._handle_run_warehouse_sql(
                parsed_args,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=working_memory,
                now=now,
            )
        if isinstance(parsed_args, RunDuckdbSqlArgs):
            return await self._handle_run_duckdb_sql(
                parsed_args,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=working_memory,
                now=now,
            )
        if isinstance(parsed_args, RenderReportBlockArgs):
            return await self._handle_render_report_block(
                parsed_args, user_context=user_context, working_memory=working_memory
            )
        if isinstance(parsed_args, AskUserArgs):
            return self._handle_ask_user(parsed_args, working_memory)
        if isinstance(parsed_args, ProposeMemoryArgs):
            return await self._handle_propose_memory(
                parsed_args, user_context=user_context, working_memory=working_memory, now=now
            )
        raise AssertionError(f"Unhandled tool arguments model: {type(parsed_args).__name__}")

    def _parse_arguments(
        self, arguments: str | Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        if isinstance(arguments, Mapping):
            return dict(arguments), None
        if isinstance(arguments, str):
            text = arguments.strip()
            if not text:
                return {}, None
            try:
                loaded = json.loads(text)
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON arguments: {exc.msg}."
            if not isinstance(loaded, dict):
                return None, "Tool arguments JSON must decode to an object."
            return loaded, None
        return None, "Tool arguments must be a JSON string or mapping."

    async def _handle_retrieve_context(
        self,
        args: RetrieveContextArgs,
        user_context: UserContext,
        working_memory: ProtectedWorkingMemory,
    ) -> ToolExecutionOutcome:
        try:
            ctx = await self._deps.retriever.retrieve_context(
                args.query,
                datasource_id=args.datasource_id,
                date_range=args.resolved_date_range(),
                table_limit=args.table_limit,
                metric_limit=args.metric_limit,
                term_limit=args.term_limit,
                fewshot_limit=args.fewshot_limit,
            )
        except FailClosedError as exc:
            return _error_outcome(
                "retrieve_context",
                "fail_closed",
                exc.code,
                exc.message,
                working_memory,
                details=exc.details,
            )
        except (RecoverableToolError, RetryableTransientError) as exc:
            return _error_outcome(
                "retrieve_context",
                "recoverable",
                exc.code,
                exc.message,
                working_memory,
                details=exc.details,
            )

        authorized_tables = tuple(
            tbl for tbl in ctx.tables if _is_table_authorized(tbl.table_fqn, user_context)
        )
        authorized_specs = {
            fqn: spec
            for fqn, spec in ctx.table_specs.items()
            if _is_table_authorized(fqn, user_context)
        }
        authorized_anchors = tuple(
            anchor
            for anchor in ctx.value_anchors
            if _is_table_authorized(anchor.table_fqn, user_context)
        )
        authorized_directory = tuple(
            entry
            for entry in ctx.catalog_directory
            if _is_table_authorized(entry.split(":", 1)[0], user_context)
        )
        filtered_ctx = ctx.model_copy(
            update={
                "tables": authorized_tables,
                "table_specs": authorized_specs,
                "value_anchors": authorized_anchors,
                "catalog_directory": authorized_directory,
            }
        )
        merged_wm = working_memory.merge_retrieved_context(filtered_ctx)
        visible_tables = tuple(
            dict.fromkeys(
                fqn
                for fqn in (
                    *merged_wm.visible_tables,
                    *(tbl.table_fqn for tbl in authorized_tables),
                )
                if _is_table_authorized(fqn, user_context)
            )
        )
        updated_wm = merged_wm.model_copy(update={"visible_tables": visible_tables})
        return ToolExecutionOutcome(
            tool_name="retrieve_context",
            content=_dump_json(_summarize_retrieved_context(filtered_ctx)),
            working_memory=updated_wm,
        )

    async def _handle_load_skill(
        self,
        args: LoadSkillArgs,
        user_context: UserContext,
        policy: HarnessPolicy,
        working_memory: ProtectedWorkingMemory,
    ) -> ToolExecutionOutcome:
        if self._deps.skill_registry is None:
            return _error_outcome(
                "load_skill",
                "recoverable",
                "SKILL_REGISTRY_UNAVAILABLE",
                "SkillRegistry is not configured in runtime dependencies.",
                working_memory,
            )
        skill = await self._deps.skill_registry.get_skill(
            args.skill_key,
            user_id=user_context.user_id,
            department_id=user_context.dept_id,
        )
        if skill is None:
            return _error_outcome(
                "load_skill",
                "recoverable",
                "SKILL_NOT_FOUND",
                f"Skill '{args.skill_key}' was not found.",
                working_memory,
            )
        if policy.mode == "fast" and skill.kind is SkillKind.ANALYSIS:
            return _error_outcome(
                "load_skill",
                "recoverable",
                "SKILL_DISABLED_IN_FAST_MODE",
                f"Analysis skill '{skill.skill_key}' is disabled in fast mode; "
                "proceed directly or switch to deep mode.",
                working_memory,
            )
        payload = {
            "status": "ok",
            "skill_key": skill.skill_key,
            "kind": skill.kind.value,
            "scope": skill.scope.value,
            "name": skill.name,
            "description": skill.description,
            "version": skill.version,
            "content_markdown": skill.content_markdown,
            "config_json": dict(skill.config_json),
        }
        return ToolExecutionOutcome(
            tool_name="load_skill",
            content=_dump_json(payload),
            working_memory=working_memory,
            loaded_skill=skill,
        )

    async def _record_lineage_and_invalidate(
        self,
        *,
        meta: DataObjectMeta,
        replaces_obj_id: str | None,
        session_id: str,
        user_id: str,
        working_memory: ProtectedWorkingMemory,
        now: datetime | None,
    ) -> tuple[ProtectedWorkingMemory, tuple[str, ...]]:
        invalidated_ids: tuple[str, ...] = ()
        if self._deps.lineage_manager is not None:
            if replaces_obj_id is not None:
                plan = await self._deps.lineage_manager.apply_invalidation(
                    session_id,
                    changed_obj_ids=[replaces_obj_id],
                    now=now,
                    mark_cross_day_stale=True,
                )
                invalidated_ids = plan.stale_ids
            await self._deps.lineage_manager.record_object(
                meta, session_id=session_id, user_id=user_id
            )
            records = await self._deps.lineage_manager.list_session_objects(session_id)
            return _merge_lineage_records(working_memory, records), invalidated_ids

        updated_wm = working_memory
        if replaces_obj_id is not None:
            updated_wm, invalidated_ids = _apply_local_invalidation(updated_wm, replaces_obj_id)
        objects_by_id = {obj.obj_id: obj for obj in updated_wm.data_objects}
        objects_by_id[meta.obj_id] = meta
        statuses = dict(updated_wm.lineage_statuses)
        statuses[meta.obj_id] = LineageStatus.ACTIVE
        reasons = dict(updated_wm.lineage_stale_reasons)
        reasons.pop(meta.obj_id, None)
        return (
            updated_wm.model_copy(
                update={
                    "data_objects": tuple(objects_by_id.values()),
                    "lineage_statuses": statuses,
                    "lineage_stale_reasons": reasons,
                }
            ),
            invalidated_ids,
        )

    async def _save_sql_audit(self, record: SqlAuditRecord) -> None:
        if self._deps.audit_store is not None:
            await self._deps.audit_store.save_sql_log(record)

    async def _build_sql_error_outcome(
        self,
        *,
        tool_name: Literal["run_warehouse_sql", "run_duckdb_sql"],
        exc: DataPilotError,
        raw_sql: str,
        datasource_id: str | None,
        dialect: str,
        upstream_ids: tuple[str, ...],
        accessed_tables: list[str],
        elapsed_ms: float,
        user_context: UserContext,
        session_id: str,
        trace_id: str,
        working_memory: ProtectedWorkingMemory,
    ) -> ToolExecutionOutcome:
        if isinstance(exc, FailClosedError):
            error_kind: ToolErrorKind = "fail_closed"
            audit_decision: Literal["blocked", "error"] = "blocked"
            block_gate = "fail_closed"
            event_decision: SqlEventDecision = "blocked_fail_closed"
        elif isinstance(exc, RecoverableToolError):
            error_kind = "recoverable"
            audit_decision = "blocked"
            block_gate = "recoverable"
            event_decision = "blocked_recoverable"
        else:
            error_kind = "recoverable"
            audit_decision = "error"
            block_gate = "transient"
            event_decision = "error"

        await self._save_sql_audit(
            SqlAuditRecord(
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_context.user_id,
                datasource_id=datasource_id,
                dialect=dialect,
                raw_sql=raw_sql,
                rewritten_sql=None,
                accessed_tables=accessed_tables,
                rls_rewritten=False,
                decision=audit_decision,
                block_gate=block_gate,
                block_code=exc.code,
                error_message=exc.message,
                elapsed_ms=elapsed_ms,
            )
        )
        sql_event = SqlExecutionEventPayload(
            tool_name=tool_name,
            datasource_id=datasource_id,
            engine=dialect or "unknown",
            raw_sql=raw_sql,
            executed_sql=None,
            rls_applied=False,
            elapsed_ms=elapsed_ms,
            upstream_ids=upstream_ids,
            decision=event_decision,
            error_code=exc.code,
        )
        return _error_outcome(
            tool_name,
            error_kind,
            exc.code,
            exc.message,
            working_memory,
            details=exc.details,
            sql_event=sql_event,
        )

    async def _build_unexpected_sql_error_outcome(
        self,
        *,
        tool_name: Literal["run_warehouse_sql", "run_duckdb_sql"],
        exc: Exception,
        raw_sql: str,
        datasource_id: str | None,
        dialect: str,
        upstream_ids: tuple[str, ...],
        accessed_tables: list[str],
        elapsed_ms: float,
        user_context: UserContext,
        session_id: str,
        trace_id: str,
        working_memory: ProtectedWorkingMemory,
    ) -> ToolExecutionOutcome:
        error_code = "ADAPTER_EXECUTION_ERROR"
        err_msg = str(exc).strip() or type(exc).__name__
        await self._save_sql_audit(
            SqlAuditRecord(
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_context.user_id,
                datasource_id=datasource_id,
                dialect=dialect,
                raw_sql=raw_sql,
                rewritten_sql=None,
                accessed_tables=accessed_tables,
                rls_rewritten=False,
                decision="error",
                block_gate="adapter_error",
                block_code=error_code,
                error_message=err_msg,
                elapsed_ms=elapsed_ms,
            )
        )
        sql_event = SqlExecutionEventPayload(
            tool_name=tool_name,
            datasource_id=datasource_id,
            engine=dialect or "unknown",
            raw_sql=raw_sql,
            executed_sql=None,
            rls_applied=False,
            elapsed_ms=elapsed_ms,
            upstream_ids=upstream_ids,
            decision="error",
            error_code=error_code,
        )
        return _error_outcome(
            tool_name,
            "recoverable",
            error_code,
            err_msg,
            working_memory,
            details={"exception_type": type(exc).__name__},
            sql_event=sql_event,
        )

    async def _hydrate_missing_table_specs(
        self,
        working_memory: ProtectedWorkingMemory,
        user_context: UserContext,
        *,
        datasource_id: str,
    ) -> dict[str, TableGuardrailSpec]:
        if self._deps.semantic_store is None:
            return {}
        visible_authorized = {
            name.strip().lower()
            for name in (
                *working_memory.visible_tables,
                *(tbl.table_fqn for tbl in working_memory.tables),
            )
            if name.strip() and _is_table_authorized(name, user_context)
        }
        known_specs = {tbl.table_fqn.lower() for tbl in working_memory.tables} | {
            key.strip().lower() for key in working_memory.table_specs
        }
        missing = visible_authorized - known_specs
        if not missing:
            return {}

        bundle = await self._deps.semantic_store.export_bundle()
        filters_by_table: dict[str, list[Any]] = defaultdict(list)
        additivity_by_table: dict[str, dict[str, Additivity]] = defaultdict(dict)
        for metric in bundle.metrics:
            for route in metric.routes:
                fqn = route.table_fqn.lower()
                if fqn not in missing:
                    continue
                filters_by_table[fqn].extend(metric.default_filters)
                filters_by_table[fqn].extend(route.filters)
                expr_col = (route.expression or metric.expression).strip().lower()
                if metric.additivity is not Additivity.NONE and _SIMPLE_COL_RE.match(expr_col):
                    additivity_by_table[fqn].setdefault(expr_col, metric.additivity)

        matched_tables: dict[str, TableCatalogEntry] = {}
        for tbl in bundle.tables:
            fqn = tbl.table_fqn.lower()
            if fqn not in missing:
                continue
            if fqn not in matched_tables or tbl.datasource_id == datasource_id:
                matched_tables[fqn] = tbl

        hydrated: dict[str, TableGuardrailSpec] = {}
        for fqn, tbl in matched_tables.items():
            extra_filters = tuple(filters_by_table.get(fqn, ()))
            spec = tbl.to_guardrail_spec(extra_required_filters=extra_filters)
            metric_add = additivity_by_table.get(fqn)
            if metric_add:
                table_cols = {col.column_name for col in tbl.columns}
                merged_add = dict(spec.column_additivity)
                changed = False
                for col_name, additivity in metric_add.items():
                    if col_name in table_cols and col_name not in merged_add:
                        merged_add[col_name] = additivity
                        changed = True
                if changed:
                    spec = spec.model_copy(update={"column_additivity": merged_add})
            hydrated[fqn] = spec
        return hydrated

    async def _handle_run_warehouse_sql(
        self,
        args: RunWarehouseSqlArgs,
        *,
        user_context: UserContext,
        session_id: str,
        trace_id: str,
        working_memory: ProtectedWorkingMemory,
        now: datetime | None,
    ) -> ToolExecutionOutcome:
        datasource_id = args.datasource_id or self._deps.default_datasource_id
        adapter = self._deps.adapters.get(datasource_id)
        if adapter is None:
            exc = RecoverableToolError(
                "UNKNOWN_DATASOURCE",
                f"Datasource '{datasource_id}' is not registered.",
                details={
                    "datasource_id": datasource_id,
                    "available_datasources": sorted(self._deps.adapters),
                },
            )
            return await self._build_sql_error_outcome(
                tool_name="run_warehouse_sql",
                exc=exc,
                raw_sql=args.sql,
                datasource_id=datasource_id,
                dialect="",
                upstream_ids=(),
                accessed_tables=[],
                elapsed_ms=0.0,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=working_memory,
            )

        dialect = adapter.dialect.strip().lower()
        hydrated_specs = await self._hydrate_missing_table_specs(
            working_memory, user_context, datasource_id=datasource_id
        )
        effective_wm = (
            working_memory.model_copy(
                update={"table_specs": {**working_memory.table_specs, **hydrated_specs}}
            )
            if hydrated_specs
            else working_memory
        )
        guardrail_ctx = _build_guardrail_context(
            effective_wm, user_context, dialect, extra_specs=hydrated_specs
        )
        started = time.perf_counter()
        try:
            result = await self._deps.data_executor.run_warehouse_sql(
                args.sql,
                adapter,
                guardrail_ctx,
                obj_id=args.obj_id,
                max_rows=args.max_rows,
                column_additivity=args.column_additivity,
            )
        except DataPilotError as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return await self._build_sql_error_outcome(
                tool_name="run_warehouse_sql",
                exc=exc,
                raw_sql=args.sql,
                datasource_id=datasource_id,
                dialect=dialect,
                upstream_ids=(),
                accessed_tables=_extract_error_tables(exc),
                elapsed_ms=elapsed_ms,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=effective_wm,
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return await self._build_unexpected_sql_error_outcome(
                tool_name="run_warehouse_sql",
                exc=exc,
                raw_sql=args.sql,
                datasource_id=datasource_id,
                dialect=dialect,
                upstream_ids=(),
                accessed_tables=[],
                elapsed_ms=elapsed_ms,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=effective_wm,
            )

        updated_wm, invalidated_ids = await self._record_lineage_and_invalidate(
            meta=result.meta,
            replaces_obj_id=args.replaces_obj_id,
            session_id=session_id,
            user_id=user_context.user_id,
            working_memory=effective_wm,
            now=now,
        )
        await self._save_sql_audit(
            SqlAuditRecord(
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_context.user_id,
                datasource_id=datasource_id,
                dialect=dialect,
                raw_sql=args.sql,
                rewritten_sql=result.guardrail.safe_sql,
                accessed_tables=list(result.guardrail.referenced_tables),
                rls_rewritten=result.guardrail.rewritten_rls,
                decision="allowed",
                row_count=result.meta.row_count,
                elapsed_ms=result.elapsed_ms,
            )
        )
        sql_event = SqlExecutionEventPayload(
            tool_name="run_warehouse_sql",
            datasource_id=datasource_id,
            engine=dialect,
            raw_sql=args.sql,
            executed_sql=result.guardrail.safe_sql,
            rls_applied=result.guardrail.rewritten_rls,
            obj_id=result.meta.obj_id,
            row_count=result.meta.row_count,
            elapsed_ms=result.elapsed_ms,
            upstream_ids=(),
            decision="allowed",
            error_code=None,
        )
        content_payload: dict[str, Any] = {
            "status": "ok",
            "obj_id": result.meta.obj_id,
            "row_count": result.meta.row_count,
            "columns": [
                {
                    "name": col.name,
                    "data_type": col.data_type.value,
                    "additivity": col.additivity.value,
                }
                for col in result.meta.columns
            ],
            "truncated_rows": result.preview.truncated_rows,
            "preview": result.preview.rendered_text,
        }
        if result.zero_row_probes:
            content_payload["zero_row_probes"] = [
                {"predicate_sql": probe.predicate_sql, "matched": probe.matched}
                for probe in result.zero_row_probes
            ]
        if invalidated_ids:
            content_payload["invalidated_obj_ids"] = list(invalidated_ids)
        return ToolExecutionOutcome(
            tool_name="run_warehouse_sql",
            content=_dump_json(content_payload),
            working_memory=updated_wm,
            sql_event=sql_event,
            invalidated_obj_ids=invalidated_ids,
        )

    async def _handle_run_duckdb_sql(
        self,
        args: RunDuckdbSqlArgs,
        *,
        user_context: UserContext,
        session_id: str,
        trace_id: str,
        working_memory: ProtectedWorkingMemory,
        now: datetime | None,
    ) -> ToolExecutionOutcome:
        objects_by_id = {obj.obj_id: obj for obj in working_memory.data_objects}
        input_objects: list[DataObjectMeta] = []
        for obj_id in args.input_obj_ids:
            meta = objects_by_id.get(obj_id)
            if meta is None:
                exc = RecoverableToolError(
                    "UNKNOWN_DATA_OBJECT",
                    f"DataObject '{obj_id}' does not exist in current session working memory.",
                    details={"obj_id": obj_id},
                )
                return await self._build_sql_error_outcome(
                    tool_name="run_duckdb_sql",
                    exc=exc,
                    raw_sql=args.sql,
                    datasource_id=None,
                    dialect="duckdb",
                    upstream_ids=args.input_obj_ids,
                    accessed_tables=list(args.input_obj_ids),
                    elapsed_ms=0.0,
                    user_context=user_context,
                    session_id=session_id,
                    trace_id=trace_id,
                    working_memory=working_memory,
                )
            status = working_memory.lineage_statuses.get(obj_id, LineageStatus.ACTIVE)
            if status is not LineageStatus.ACTIVE:
                reason = working_memory.lineage_stale_reasons.get(obj_id) or status.value
                exc = RecoverableToolError(
                    "STALE_DATA_OBJECT",
                    f"DataObject '{obj_id}' is {status.value} ({reason}) and cannot be queried "
                    "by DuckDB; re-query upstream warehouse data first.",
                    details={"obj_id": obj_id, "status": status.value, "stale_reason": reason},
                )
                return await self._build_sql_error_outcome(
                    tool_name="run_duckdb_sql",
                    exc=exc,
                    raw_sql=args.sql,
                    datasource_id=None,
                    dialect="duckdb",
                    upstream_ids=args.input_obj_ids,
                    accessed_tables=list(args.input_obj_ids),
                    elapsed_ms=0.0,
                    user_context=user_context,
                    session_id=session_id,
                    trace_id=trace_id,
                    working_memory=working_memory,
                )
            input_objects.append(meta)

        pii_columns = frozenset(
            col for grant in user_context.table_grants.values() for col in grant.pii_columns
        )
        started = time.perf_counter()
        try:
            result = self._deps.data_executor.run_duckdb_sql(
                args.sql,
                input_objects,
                output_obj_id=args.output_obj_id,
                column_additivity=args.column_additivity,
                pii_columns=pii_columns,
            )
        except DataPilotError as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return await self._build_sql_error_outcome(
                tool_name="run_duckdb_sql",
                exc=exc,
                raw_sql=args.sql,
                datasource_id=None,
                dialect="duckdb",
                upstream_ids=args.input_obj_ids,
                accessed_tables=list(args.input_obj_ids),
                elapsed_ms=elapsed_ms,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=working_memory,
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return await self._build_unexpected_sql_error_outcome(
                tool_name="run_duckdb_sql",
                exc=exc,
                raw_sql=args.sql,
                datasource_id=None,
                dialect="duckdb",
                upstream_ids=args.input_obj_ids,
                accessed_tables=list(args.input_obj_ids),
                elapsed_ms=elapsed_ms,
                user_context=user_context,
                session_id=session_id,
                trace_id=trace_id,
                working_memory=working_memory,
            )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

        updated_wm, invalidated_ids = await self._record_lineage_and_invalidate(
            meta=result.meta,
            replaces_obj_id=args.replaces_obj_id,
            session_id=session_id,
            user_id=user_context.user_id,
            working_memory=working_memory,
            now=now,
        )
        await self._save_sql_audit(
            SqlAuditRecord(
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_context.user_id,
                datasource_id=None,
                dialect="duckdb",
                raw_sql=args.sql,
                rewritten_sql=args.sql,
                accessed_tables=list(result.meta.upstream_ids),
                rls_rewritten=False,
                decision="allowed",
                row_count=result.meta.row_count,
                elapsed_ms=elapsed_ms,
            )
        )
        sql_event = SqlExecutionEventPayload(
            tool_name="run_duckdb_sql",
            datasource_id=None,
            engine="duckdb",
            raw_sql=args.sql,
            executed_sql=args.sql,
            rls_applied=False,
            obj_id=result.meta.obj_id,
            row_count=result.meta.row_count,
            elapsed_ms=elapsed_ms,
            upstream_ids=result.meta.upstream_ids,
            decision="allowed",
            error_code=None,
        )
        content_payload: dict[str, Any] = {
            "status": "ok",
            "obj_id": result.meta.obj_id,
            "upstream_ids": list(result.meta.upstream_ids),
            "row_count": result.meta.row_count,
            "columns": [
                {
                    "name": col.name,
                    "data_type": col.data_type.value,
                    "additivity": col.additivity.value,
                }
                for col in result.meta.columns
            ],
            "truncated_rows": result.preview.truncated_rows,
            "preview": result.preview.rendered_text,
        }
        if invalidated_ids:
            content_payload["invalidated_obj_ids"] = list(invalidated_ids)
        return ToolExecutionOutcome(
            tool_name="run_duckdb_sql",
            content=_dump_json(content_payload),
            working_memory=updated_wm,
            sql_event=sql_event,
            invalidated_obj_ids=invalidated_ids,
        )

    async def _handle_render_report_block(
        self,
        args: RenderReportBlockArgs,
        *,
        user_context: UserContext,
        working_memory: ProtectedWorkingMemory,
    ) -> ToolExecutionOutcome:
        objects_by_id = {obj.obj_id: obj for obj in working_memory.data_objects}
        meta = objects_by_id.get(args.obj_id)
        if meta is None:
            return _error_outcome(
                "render_report_block",
                "recoverable",
                "UNKNOWN_DATA_OBJECT",
                f"DataObject '{args.obj_id}' does not exist in current session working memory.",
                working_memory,
                details={"obj_id": args.obj_id},
            )
        status = working_memory.lineage_statuses.get(args.obj_id, LineageStatus.ACTIVE)
        if status is not LineageStatus.ACTIVE:
            reason = working_memory.lineage_stale_reasons.get(args.obj_id) or status.value
            return _error_outcome(
                "render_report_block",
                "recoverable",
                "STALE_DATA_OBJECT",
                f"DataObject '{args.obj_id}' is {status.value} ({reason}) and cannot be charted.",
                working_memory,
                details={"obj_id": args.obj_id, "status": status.value, "stale_reason": reason},
            )

        spec = ChartSpec(
            chart_type=args.chart_type,
            obj_id=args.obj_id,
            title=args.title,
            encodings=args.encodings,
            template_id=args.template_id,
            note=args.note,
        )
        try:
            eligible = validate_chart_eligibility(spec, meta)
        except RecoverableToolError as exc:
            return _error_outcome(
                "render_report_block",
                "recoverable",
                exc.code,
                exc.message,
                working_memory,
                details=exc.details,
            )

        template_config: dict[str, Any] | None = None
        if args.template_id is not None:
            if self._deps.skill_registry is None:
                return _error_outcome(
                    "render_report_block",
                    "recoverable",
                    "SKILL_REGISTRY_UNAVAILABLE",
                    "SkillRegistry is not configured; cannot validate chart template_id.",
                    working_memory,
                )
            skill = await self._deps.skill_registry.get_skill(
                args.template_id,
                user_id=user_context.user_id,
                department_id=user_context.dept_id,
            )
            if skill is None:
                return _error_outcome(
                    "render_report_block",
                    "recoverable",
                    "CHART_TEMPLATE_NOT_FOUND",
                    f"Chart template '{args.template_id}' was not found in SkillRegistry.",
                    working_memory,
                    details={"template_id": args.template_id},
                )
            if skill.kind is not SkillKind.CHART:
                return _error_outcome(
                    "render_report_block",
                    "recoverable",
                    "INVALID_CHART_TEMPLATE",
                    f"Skill '{args.template_id}' is not a chart template (kind={skill.kind}).",
                    working_memory,
                    details={"template_id": args.template_id},
                )
            expected_chart = skill.config_json.get("chart_type")
            if expected_chart is not None and str(expected_chart).lower() != spec.chart_type.value:
                return _error_outcome(
                    "render_report_block",
                    "recoverable",
                    "TEMPLATE_CHART_TYPE_MISMATCH",
                    f"Chart template '{args.template_id}' expects chart_type '{expected_chart}', "
                    f"got '{spec.chart_type.value}'.",
                    working_memory,
                    details={
                        "template_id": args.template_id,
                        "expected_chart_type": str(expected_chart),
                        "actual_chart_type": spec.chart_type.value,
                    },
                )
            template_config = dict(skill.config_json) if skill.config_json else None

        chart_block = ChartBlockPayload(
            spec=spec,
            eligible_chart_types=eligible,
            template_config=template_config,
            caption=args.caption,
        )
        content_payload = {
            "status": "ok",
            "obj_id": spec.obj_id,
            "chart_type": spec.chart_type.value,
            "title": spec.title,
            "template_id": spec.template_id,
            "eligible_chart_types": [chart.value for chart in eligible],
        }
        return ToolExecutionOutcome(
            tool_name="render_report_block",
            content=_dump_json(content_payload),
            working_memory=working_memory,
            chart_block=chart_block,
        )

    def _handle_ask_user(
        self, args: AskUserArgs, working_memory: ProtectedWorkingMemory
    ) -> ToolExecutionOutcome:
        payload = AskUserPayload(
            question=args.question,
            options=args.options,
            reason=args.reason,
        )
        interrupt_payload: dict[str, Any] = {
            "kind": "ask_user",
            **payload.model_dump(mode="json"),
        }
        return ToolExecutionOutcome(
            tool_name="ask_user",
            content=_dump_json(
                {"status": "awaiting_user_input", **payload.model_dump(mode="json")}
            ),
            working_memory=working_memory,
            interrupt_payload=interrupt_payload,
        )

    async def _collect_certified_metrics(
        self, working_memory: ProtectedWorkingMemory
    ) -> list[SemanticMetric]:
        by_name: dict[str, SemanticMetric] = {
            metric.name: metric for metric in working_memory.metrics if metric.status == "certified"
        }
        if self._deps.semantic_store is not None:
            bundle = await self._deps.semantic_store.export_bundle()
            for metric in bundle.metrics:
                if metric.status == "certified":
                    by_name[metric.name] = metric
        return list(by_name.values())

    async def _handle_propose_memory(
        self,
        args: ProposeMemoryArgs,
        *,
        user_context: UserContext,
        working_memory: ProtectedWorkingMemory,
        now: datetime | None,
    ) -> ToolExecutionOutcome:
        if self._deps.preference_manager is None:
            return _error_outcome(
                "propose_memory",
                "recoverable",
                "PREFERENCE_MANAGER_UNAVAILABLE",
                "PreferenceManager is not configured in runtime dependencies.",
                working_memory,
            )

        certified_metrics = await self._collect_certified_metrics(working_memory)
        try:
            norm_key, norm_val, clean_desc = validate_preference_proposal(
                args.preference_key,
                args.preference_value,
                description=args.description,
                certified_metrics=certified_metrics,
            )
            owner_id = (
                user_context.user_id if args.scope is PreferenceScope.USER else user_context.dept_id
            )
            pref = await self._deps.preference_manager.propose(
                args.scope,
                owner_id,
                norm_key,
                norm_val,
                description=clean_desc,
                now=now,
            )
        except FailClosedError as exc:
            return _error_outcome(
                "propose_memory",
                "fail_closed",
                exc.code,
                exc.message,
                working_memory,
                details=exc.details,
            )
        except RecoverableToolError as exc:
            return _error_outcome(
                "propose_memory",
                "recoverable",
                exc.code,
                exc.message,
                working_memory,
                details=exc.details,
            )

        if pref.status is not PreferenceStatus.PROPOSED:
            raise FailClosedError(
                "PREFERENCE_STATUS_INVARIANT_VIOLATED",
                f"propose_memory must create status='proposed', got '{pref.status.value}'.",
            )
        content_payload = {
            "status": "proposed",
            "preference_id": pref.id,
            "scope": pref.scope.value,
            "preference_key": pref.preference_key,
            "preference_value": pref.preference_value,
            "message": "Preference draft created; awaiting explicit user confirmation.",
        }
        return ToolExecutionOutcome(
            tool_name="propose_memory",
            content=_dump_json(content_payload),
            working_memory=working_memory,
            proposed_preference_id=pref.id,
        )


__all__ = [
    "ALL_ATOMIC_TOOLS",
    "ALLOWED_PREFERENCE_PREFIXES",
    "AgentToolExecutor",
    "AskUserArgs",
    "LoadSkillArgs",
    "MAX_PREFERENCE_DESCRIPTION_LEN",
    "MAX_PREFERENCE_LIST_LEN",
    "MAX_PREFERENCE_STRING_LEN",
    "ProposeMemoryArgs",
    "RenderReportBlockArgs",
    "RetrieveContextArgs",
    "RunDuckdbSqlArgs",
    "RunWarehouseSqlArgs",
    "TOOL_ARG_MODELS",
    "ToolErrorKind",
    "ToolExecutionOutcome",
    "build_openai_tool_schemas",
    "validate_preference_proposal",
]
