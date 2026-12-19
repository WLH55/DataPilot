"""OpenTelemetry instrumentation, structured logging, and PostgreSQL audit ledger."""

from __future__ import annotations

from datapilot.observability.audit import (
    AuditStore,
    AuditTraceRecord,
    SqlAuditRecord,
    SqlDecision,
)
from datapilot.observability.logging import (
    bind_trace_context,
    clear_trace_context,
    configure_logging,
    get_logger,
)
from datapilot.observability.tracing import (
    ATTR_DATAPILOT_DEPT_ID,
    ATTR_DATAPILOT_ERROR_CODE,
    ATTR_DATAPILOT_MODE,
    ATTR_DATAPILOT_SESSION_ID,
    ATTR_DATAPILOT_TRACE_ID,
    ATTR_DATAPILOT_USER_ID,
    ATTR_GEN_AI_REQUEST_MODEL,
    ATTR_GEN_AI_SYSTEM,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    PostgresSpanExporter,
    RecordedSpan,
    SpanSink,
    SpanStatus,
    TelemetryRuntime,
    setup_telemetry,
    trace_span,
)

__all__ = [
    "ATTR_DATAPILOT_DEPT_ID",
    "ATTR_DATAPILOT_ERROR_CODE",
    "ATTR_DATAPILOT_MODE",
    "ATTR_DATAPILOT_SESSION_ID",
    "ATTR_DATAPILOT_TRACE_ID",
    "ATTR_DATAPILOT_USER_ID",
    "ATTR_GEN_AI_REQUEST_MODEL",
    "ATTR_GEN_AI_SYSTEM",
    "ATTR_GEN_AI_USAGE_INPUT_TOKENS",
    "ATTR_GEN_AI_USAGE_OUTPUT_TOKENS",
    "AuditStore",
    "AuditTraceRecord",
    "PostgresSpanExporter",
    "RecordedSpan",
    "SpanSink",
    "SpanStatus",
    "SqlAuditRecord",
    "SqlDecision",
    "TelemetryRuntime",
    "bind_trace_context",
    "clear_trace_context",
    "configure_logging",
    "get_logger",
    "setup_telemetry",
    "trace_span",
]
