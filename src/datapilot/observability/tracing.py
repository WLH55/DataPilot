"""Standard OpenTelemetry instrumentation and PostgreSQL-friendly span exporter."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, overload

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span, Status, StatusCode, Tracer
from pydantic import BaseModel, ConfigDict, Field

from datapilot.core.errors import DataPilotError
from datapilot.observability.audit import AuditStore, AuditTraceRecord

type SpanStatus = Literal["ok", "error", "unset"]
type SpanSink = Callable[[Sequence[RecordedSpan]], None]

ATTR_GEN_AI_SYSTEM = "gen_ai.system"
ATTR_GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
ATTR_GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
ATTR_GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
ATTR_DATAPILOT_TRACE_ID = "datapilot.trace_id"
ATTR_DATAPILOT_SESSION_ID = "datapilot.session_id"
ATTR_DATAPILOT_USER_ID = "datapilot.user_id"
ATTR_DATAPILOT_DEPT_ID = "datapilot.dept_id"
ATTR_DATAPILOT_MODE = "datapilot.mode"
ATTR_DATAPILOT_ERROR_CODE = "datapilot.error_code"

_STATUS_MAP: dict[StatusCode, SpanStatus] = {
    StatusCode.OK: "ok",
    StatusCode.ERROR: "error",
    StatusCode.UNSET: "unset",
}


def _normalize_attribute_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (tuple, list)):
        return [_normalize_attribute_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _normalize_attribute_value(v) for k, v in value.items()}
    return str(value)


def _to_otel_attribute_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, (tuple, list)) and all(
        isinstance(item, (bool, int, float, str, bytes)) for item in value
    ):
        return tuple(value)
    return json.dumps(_normalize_attribute_value(value), ensure_ascii=False, sort_keys=True)


class RecordedSpan(BaseModel):
    """Immutable normalized summary of a finished OpenTelemetry ReadableSpan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    status: SpanStatus = "unset"
    duration_ms: float = Field(default=0.0, ge=0.0)
    attributes: dict[str, Any] = Field(default_factory=dict)
    status_description: str | None = None

    @property
    def logical_trace_id(self) -> str:
        """Return explicit datapilot.trace_id when set, otherwise the OTel 32-hex trace_id."""
        custom = self.attributes.get(ATTR_DATAPILOT_TRACE_ID)
        if isinstance(custom, str) and custom.strip():
            return custom.strip()
        return self.trace_id

    def to_dict(self) -> dict[str, Any]:
        """Serialize this span into a JSONB-ready dictionary."""
        return self.model_dump(mode="json")

    @classmethod
    def from_readable_span(cls, span: ReadableSpan) -> RecordedSpan:
        """Convert an OpenTelemetry SDK ReadableSpan into a RecordedSpan summary."""
        ctx = span.get_span_context()
        trace_id = f"{ctx.trace_id:032x}" if ctx is not None else "0" * 32
        span_id = f"{ctx.span_id:016x}" if ctx is not None else "0" * 16
        parent_span_id = f"{span.parent.span_id:016x}" if span.parent is not None else None
        duration_ms = 0.0
        if span.start_time is not None and span.end_time is not None:
            duration_ms = max(0.0, (span.end_time - span.start_time) / 1_000_000.0)
        raw_attrs = span.attributes or {}
        attrs = {str(key): _normalize_attribute_value(val) for key, val in raw_attrs.items()}
        status = _STATUS_MAP.get(span.status.status_code, "unset")
        description = span.status.description or None
        return cls(
            name=span.name,
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            status=status,
            duration_ms=duration_ms,
            attributes=attrs,
            status_description=description,
        )


def _first_str_attr(spans: Sequence[RecordedSpan], key: str, default: str = "") -> str:
    for item in spans:
        val = item.attributes.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _resolve_group_trace_id(otel_trace_id: str, spans: Sequence[RecordedSpan]) -> str:
    ordered = sorted(spans, key=lambda item: item.parent_span_id is not None)
    for item in ordered:
        custom = item.attributes.get(ATTR_DATAPILOT_TRACE_ID)
        if isinstance(custom, str) and custom.strip() and custom.strip() != otel_trace_id:
            return custom.strip()
    return otel_trace_id


class PostgresSpanExporter(SpanExporter):
    """Thread-safe OTel SpanExporter that buffers normalized spans for async AuditStore flushing."""

    def __init__(
        self,
        *,
        sink: SpanSink | None = None,
        audit_store: AuditStore | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._buffer: list[RecordedSpan] = []
        self._sink = sink
        self._audit_store = audit_store
        self._shutdown = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Synchronously convert and buffer finished OTel spans without touching event loops."""
        with self._lock:
            if self._shutdown:
                return SpanExportResult.FAILURE
            recorded = [RecordedSpan.from_readable_span(span) for span in spans]
            self._buffer.extend(recorded)
            sink = self._sink
        if sink is not None and recorded:
            try:
                sink(tuple(recorded))
            except Exception:
                return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def get_finished_spans(self, *, trace_id: str | None = None) -> list[RecordedSpan]:
        """Return a snapshot of buffered spans, optionally filtered by OTel or logical trace_id."""
        with self._lock:
            snapshot = list(self._buffer)
        if trace_id is None:
            return snapshot
        target = trace_id.strip()
        matching_otel_ids = {
            item.trace_id
            for item in snapshot
            if item.trace_id == target or item.logical_trace_id == target
        }
        return [
            item
            for item in snapshot
            if item.trace_id in matching_otel_ids or item.logical_trace_id == target
        ]

    def drain_spans(self, *, trace_id: str | None = None) -> list[RecordedSpan]:
        """Remove and return buffered spans, optionally limited to a single trace_id."""
        with self._lock:
            if trace_id is None:
                drained = list(self._buffer)
                self._buffer.clear()
                return drained
            target = trace_id.strip()
            matching_otel_ids = {
                item.trace_id
                for item in self._buffer
                if item.trace_id == target or item.logical_trace_id == target
            }
            matched: list[RecordedSpan] = []
            remaining: list[RecordedSpan] = []
            for item in self._buffer:
                if item.trace_id in matching_otel_ids or item.logical_trace_id == target:
                    matched.append(item)
                else:
                    remaining.append(item)
            self._buffer = remaining
            return matched

    def clear(self) -> None:
        """Discard all buffered spans."""
        with self._lock:
            self._buffer.clear()

    async def flush_to_store(
        self,
        store: AuditStore | None = None,
        *,
        trace_id: str | None = None,
    ) -> list[AuditTraceRecord]:
        """Persist buffered spans into AuditStore grouped by logical trace_id."""
        target_store = store if store is not None else self._audit_store
        if target_store is None:
            raise ValueError("An AuditStore instance is required to flush spans.")
        drained = self.drain_spans(trace_id=trace_id)
        if not drained:
            return []
        by_otel: dict[str, list[RecordedSpan]] = {}
        for item in drained:
            by_otel.setdefault(item.trace_id, []).append(item)
        by_logical: dict[str, list[RecordedSpan]] = {}
        for otel_id, group in by_otel.items():
            resolved_id = _resolve_group_trace_id(otel_id, group)
            by_logical.setdefault(resolved_id, []).extend(group)
        saved_records: list[AuditTraceRecord] = []
        processed_count = 0
        ordered_groups = list(by_logical.items())
        try:
            for logical_id, group in ordered_groups:
                existing = await target_store.get_trace(logical_id)
                if existing is not None:
                    seen_ids = {
                        str(entry.get("span_id"))
                        for entry in existing.spans_json
                        if entry.get("span_id") is not None
                    }
                    merged_spans = list(existing.spans_json)
                    for span_item in group:
                        if span_item.span_id not in seen_ids:
                            merged_spans.append(span_item.to_dict())
                            seen_ids.add(span_item.span_id)
                    record = existing.model_copy(update={"spans_json": merged_spans})
                else:
                    roots = [item for item in group if item.parent_span_id is None]
                    latency_ms = (
                        max(item.duration_ms for item in roots)
                        if roots
                        else sum(item.duration_ms for item in group)
                    )
                    has_error = any(item.status == "error" for item in group)
                    now = datetime.now(UTC)
                    record = AuditTraceRecord(
                        trace_id=logical_id,
                        session_id=_first_str_attr(group, ATTR_DATAPILOT_SESSION_ID),
                        user_id=_first_str_attr(group, ATTR_DATAPILOT_USER_ID),
                        dept_id=_first_str_attr(group, ATTR_DATAPILOT_DEPT_ID),
                        mode=_first_str_attr(group, ATTR_DATAPILOT_MODE, default="fast"),
                        status="error" if has_error else "ok",
                        error_code=_first_str_attr(group, ATTR_DATAPILOT_ERROR_CODE) or None,
                        latency_ms=latency_ms,
                        spans_json=[item.to_dict() for item in group],
                        started_at=now,
                        finished_at=now,
                    )
                saved_records.append(await target_store.save_trace(record))
                processed_count += 1
        except Exception:
            unsaved = [
                span_item
                for _, remaining_group in ordered_groups[processed_count:]
                for span_item in remaining_group
            ]
            if unsaved:
                with self._lock:
                    self._buffer = [*unsaved, *self._buffer]
            raise
        return saved_records

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Report whether the exporter is active and ready to accept/drain spans."""
        del timeout_millis
        with self._lock:
            return not self._shutdown

    def shutdown(self) -> None:
        """Mark the exporter shut down so subsequent exports fail cleanly."""
        with self._lock:
            self._shutdown = True


@dataclass(frozen=True, slots=True)
class TelemetryRuntime[ExporterT: SpanExporter]:
    """Bundle holding an isolated OpenTelemetry TracerProvider, Tracer, and SpanExporter."""

    provider: TracerProvider
    tracer: Tracer
    exporter: ExporterT

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.provider.force_flush(
            timeout_millis=timeout_millis
        ) and self.exporter.force_flush(timeout_millis=timeout_millis)

    def shutdown(self) -> None:
        self.provider.shutdown()


@overload
def setup_telemetry(
    service_name: str = "datapilot",
    exporter: None = None,
    *,
    set_global: bool = False,
) -> TelemetryRuntime[PostgresSpanExporter]: ...


@overload
def setup_telemetry[ExporterT: SpanExporter](
    service_name: str = "datapilot",
    exporter: ExporterT = ...,
    *,
    set_global: bool = False,
) -> TelemetryRuntime[ExporterT]: ...


def setup_telemetry(
    service_name: str = "datapilot",
    exporter: SpanExporter | None = None,
    *,
    set_global: bool = False,
) -> TelemetryRuntime[Any]:
    """Create a standard OpenTelemetry TracerProvider wired with SimpleSpanProcessor."""
    cleaned_service = service_name.strip()
    if not cleaned_service:
        raise ValueError("service_name must be non-empty.")
    active_exporter: SpanExporter = exporter if exporter is not None else PostgresSpanExporter()
    resource = Resource.create({"service.name": cleaned_service})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(active_exporter))
    if set_global:
        trace.set_tracer_provider(provider)
    tracer = provider.get_tracer(cleaned_service)
    return TelemetryRuntime(provider=provider, tracer=tracer, exporter=active_exporter)


@contextmanager
def trace_span(
    tracer: Tracer,
    name: str,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Span]:
    """Run a code block inside a standard OpenTelemetry span with GenAI/DataPilot attributes."""
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("Span name must be non-empty.")
    with tracer.start_as_current_span(
        cleaned_name,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        has_custom_trace_id = False
        if attributes:
            for key, value in attributes.items():
                if value is None:
                    continue
                if key == ATTR_DATAPILOT_TRACE_ID and str(value).strip():
                    has_custom_trace_id = True
                span.set_attribute(key, _to_otel_attribute_value(value))
        if not has_custom_trace_id:
            ctx = span.get_span_context()
            if ctx is not None and ctx.trace_id:
                span.set_attribute(ATTR_DATAPILOT_TRACE_ID, f"{ctx.trace_id:032x}")
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", type(exc).__name__)
            if isinstance(exc, DataPilotError):
                span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, exc.code)
            span.set_status(Status(StatusCode.ERROR, str(exc) or type(exc).__name__))
            raise
        span.set_status(Status(StatusCode.OK))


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
    "PostgresSpanExporter",
    "RecordedSpan",
    "SpanSink",
    "SpanStatus",
    "TelemetryRuntime",
    "setup_telemetry",
    "trace_span",
]
