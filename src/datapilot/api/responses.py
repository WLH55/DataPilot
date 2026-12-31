"""Unified API response envelope, semantic string error codes, and Request ID middleware."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from datapilot.observability import bind_log_context, clear_log_context, get_logger

logger = get_logger(__name__)

CODE_OK = "OK"
REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_REQUEST_ID_CTX: ContextVar[str | None] = ContextVar("datapilot_request_id", default=None)

_HTTP_STATUS_TO_CODE: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    410: "DATA_OBJECT_EXPIRED",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_ERROR",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
}

__all__ = [
    "ApiErrorResponse",
    "ApiResponse",
    "CODE_OK",
    "REQUEST_ID_HEADER",
    "RequestIdMiddleware",
    "error_response",
    "format_http_exception_detail",
    "get_request_id",
    "http_status_to_error_code",
    "ok",
    "sanitize_or_create_request_id",
]


def sanitize_or_create_request_id(raw: str | None) -> str:
    """Preserve a valid incoming request ID or mint a fresh traceable ID."""
    if raw is not None:
        cleaned = raw.strip()
        if _REQUEST_ID_RE.match(cleaned):
            return cleaned
    return f"req_{uuid4().hex[:12]}"


def get_request_id(request: Request | None = None) -> str | None:
    """Read current request ID from request.state (survives 500) or ContextVar."""
    if request is not None:
        state_id = getattr(request.state, "request_id", None)
        if isinstance(state_id, str) and state_id:
            return state_id
    return _REQUEST_ID_CTX.get()


def http_status_to_error_code(status_code: int) -> str:
    """Map an HTTP status code to its semantic UPPER_SNAKE_CASE error code."""
    return _HTTP_STATUS_TO_CODE.get(status_code, "HTTP_ERROR")


def format_http_exception_detail(detail: Any, status_code: int) -> tuple[str, list[str]]:
    """Normalize FastAPI/Starlette HTTPException detail into (message, issues)."""
    if isinstance(detail, str) and detail.strip():
        return detail, []
    if isinstance(detail, list):
        issues = [
            str(item["msg"]) if isinstance(item, dict) and "msg" in item else str(item)
            for item in detail
        ]
        return f"请求失败 (HTTP {status_code})", issues
    if isinstance(detail, dict):
        msg = detail.get("message") or detail.get("detail") or f"请求失败 (HTTP {status_code})"
        raw_issues = detail.get("issues")
        issues = [str(x) for x in raw_issues] if isinstance(raw_issues, list) else []
        return str(msg), issues
    return f"请求失败 (HTTP {status_code})", []


class ApiResponse[T](BaseModel):
    """Unified success response envelope for all JSON REST endpoints."""

    code: str = CODE_OK
    message: str = "ok"
    data: T
    request_id: str | None = None


class ApiErrorResponse(BaseModel):
    """Unified error response envelope paired with semantic HTTP status codes."""

    code: str
    message: str
    data: None = None
    issues: list[str] = Field(default_factory=list)
    request_id: str | None = None


def ok[T](data: T, *, message: str = "ok") -> ApiResponse[T]:
    """Wrap any endpoint payload in the unified success envelope."""
    return ApiResponse(
        code=CODE_OK,
        message=message,
        data=data,
        request_id=get_request_id(),
    )


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    issues: Sequence[str] = (),
    request: Request | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build a unified JSON error response preserving HTTP status and X-Request-ID."""
    request_id = get_request_id(request)
    payload = ApiErrorResponse(
        code=code,
        message=message,
        issues=list(issues),
        request_id=request_id,
    ).model_dump(mode="json")
    out_headers = dict(headers) if headers else {}
    if request_id and not any(k.lower() == REQUEST_ID_HEADER.lower() for k in out_headers):
        out_headers[REQUEST_ID_HEADER] = request_id
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers=out_headers or None,
    )


class RequestIdMiddleware:
    """Pure ASGI middleware that propagates X-Request-ID without buffering streams."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        raw_req_id: str | None = None
        for header_name, header_val in scope.get("headers", ()):
            if header_name.lower() == b"x-request-id":
                raw_req_id = header_val.decode("latin-1", errors="ignore")
                break

        request_id = sanitize_or_create_request_id(raw_req_id)
        method = str(scope.get("method", ""))
        path = str(scope.get("path", ""))
        scope.setdefault("state", {})["request_id"] = request_id
        token = _REQUEST_ID_CTX.set(request_id)
        clear_log_context()
        bind_log_context(request_id=request_id, method=method, path=path)
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = MutableHeaders(scope=message)
                if REQUEST_ID_HEADER not in headers:
                    headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self._app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if not (path == "/api/v1/health" and status_code == 200):
                if status_code >= 500:
                    logger.error(
                        "http.request.done",
                        status_code=status_code,
                        duration_ms=duration_ms,
                    )
                elif status_code >= 400:
                    logger.warning(
                        "http.request.done",
                        status_code=status_code,
                        duration_ms=duration_ms,
                    )
                else:
                    logger.info(
                        "http.request.done",
                        status_code=status_code,
                        duration_ms=duration_ms,
                    )
            clear_log_context()
            _REQUEST_ID_CTX.reset(token)
