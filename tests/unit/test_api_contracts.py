"""Offline cross-stack REST, core contract, and SSE event alignment tests."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel

from datapilot.api.schemas import (
    AgentAskRequest,
    AgentSessionDetailResponse,
    HealthResponse,
    ObjectRowsResponse,
    ReportListItem,
    ReportListResponse,
    SessionListItem,
    SessionListResponse,
)
from datapilot.core.contracts import (
    AgentEventKind,
    ColumnDisplayMeta,
    DataObjectMeta,
    JudgeIssue,
    JudgeReview,
    PendingAsk,
    SessionTurnRecord,
)
from datapilot.core.visualization import (
    ChartEncodings,
    ChartReportBlock,
    ChartSort,
    ChartSpec,
    ChartType,
    KpiMetricItem,
    KpiReportBlock,
    TableReportBlock,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_TYPES_PATH = REPO_ROOT / "web" / "src" / "lib" / "types.ts"

_TS_INTERFACE_RE = re.compile(r"export\s+interface\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{")
_TS_FIELD_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\??\s*:")
_TS_TYPE_UNION_RE = re.compile(r"export\s+type\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+);", re.S)
_TS_STRING_LITERAL_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'')


def parse_ts_interface_fields(source: str, interface_name: str) -> set[str]:
    """Extract top-level field names from an exported TypeScript interface."""
    for match in _TS_INTERFACE_RE.finditer(source):
        if match.group(1) != interface_name:
            continue
        start = match.end()
        depth = 1
        idx = start
        while idx < len(source) and depth > 0:
            ch = source[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            idx += 1
        body = source[start : idx - 1]
        fields: set[str] = set()
        nested = 0
        for raw_line in body.splitlines():
            line = re.sub(r"//.*$", "", raw_line)
            if nested == 0:
                field_match = _TS_FIELD_RE.match(line)
                if field_match:
                    fields.add(field_match.group(1))
            nested += line.count("{") - line.count("}")
        return fields
    raise KeyError(f"TypeScript interface '{interface_name}' not found")


def parse_ts_string_union(source: str, type_name: str) -> set[str]:
    """Extract string literal union values from an exported TypeScript type alias."""
    for match in _TS_TYPE_UNION_RE.finditer(source):
        if match.group(1) != type_name:
            continue
        rhs = match.group(2)
        return {m.group(1) or m.group(2) for m in _TS_STRING_LITERAL_RE.finditer(rhs)}
    raise KeyError(f"TypeScript union type '{type_name}' not found")


def _backend_fields(model_cls: type[Any]) -> set[str]:
    if issubclass(model_cls, BaseModel):
        return set(model_cls.model_fields.keys())
    if dataclasses.is_dataclass(model_cls):
        return {f.name for f in dataclasses.fields(model_cls)}
    raise TypeError(f"Unsupported backend model type: {model_cls!r}")


def compare_contract_pairs(
    ts_source: str,
    pairs: list[tuple[type[Any], str]],
) -> list[str]:
    """Return human-readable drift messages for any mismatched backend/TS field sets."""
    drifts: list[str] = []
    for backend_cls, ts_interface in pairs:
        py_fields = _backend_fields(backend_cls)
        ts_fields = parse_ts_interface_fields(ts_source, ts_interface)
        missing_in_ts = sorted(py_fields - ts_fields)
        extra_in_ts = sorted(ts_fields - py_fields)
        if missing_in_ts or extra_in_ts:
            drifts.append(
                f"{backend_cls.__name__} <-> {ts_interface}: "
                f"missing_in_ts={missing_in_ts}, extra_in_ts={extra_in_ts}"
            )
    return drifts


def test_backend_and_frontend_rest_and_core_contracts_align() -> None:
    """Core REST schemas and core/contracts models must match web/src/lib/types.ts fields."""
    ts_source = WEB_TYPES_PATH.read_text(encoding="utf-8")
    pairs: list[tuple[type[Any], str]] = [
        # REST API schemas (src/datapilot/api/schemas.py)
        (AgentAskRequest, "AgentAskStreamRequest"),
        (ObjectRowsResponse, "ObjectRowsResponse"),
        (SessionListItem, "SessionListItem"),
        (SessionListResponse, "SessionListResponse"),
        (ReportListItem, "ReportListItem"),
        (ReportListResponse, "ReportListResponse"),
        (AgentSessionDetailResponse, "SessionDetail"),
        (HealthResponse, "HealthResponse"),
        # Core contracts & visualization models
        (PendingAsk, "PendingAsk"),
        (JudgeIssue, "JudgeIssue"),
        (JudgeReview, "JudgeReview"),
        (SessionTurnRecord, "SessionTurnRecord"),
        (ColumnDisplayMeta, "ColumnDisplayMeta"),
        (DataObjectMeta, "DataObjectMeta"),
        (ChartSpec, "ChartSpec"),
        (ChartEncodings, "ChartEncodings"),
        (ChartSort, "ChartSort"),
        (KpiMetricItem, "KpiMetricItem"),
        (KpiReportBlock, "KpiReportBlock"),
        (ChartReportBlock, "ChartReportBlock"),
        (TableReportBlock, "TableReportBlock"),
    ]
    drifts = compare_contract_pairs(ts_source, pairs)
    assert drifts == [], "Cross-stack contract drift detected:\n" + "\n".join(drifts)


def test_sse_event_kinds_and_chart_types_align() -> None:
    """Backend AgentEventKind and ChartType literals must match frontend TS unions."""
    ts_source = WEB_TYPES_PATH.read_text(encoding="utf-8")
    assert set(get_args(AgentEventKind)) == parse_ts_string_union(ts_source, "AgentStreamEventKind")
    assert set(get_args(ChartType)) == parse_ts_string_union(ts_source, "ChartType")


def test_contract_comparator_detects_field_drift() -> None:
    """Self-test ensuring field renames/additions/deletions are caught deterministically."""
    synthetic_ts = """
export interface HealthResponse {
  status: "ok";
  env?: "dev" | "test" | "prod";
  auth_mode: "token";
  stale_extra_field: string;
}
"""
    drifts = compare_contract_pairs(synthetic_ts, [(HealthResponse, "HealthResponse")])
    assert len(drifts) == 1
    assert "patrol_interval_minutes" in drifts[0]
    assert "stale_extra_field" in drifts[0]
