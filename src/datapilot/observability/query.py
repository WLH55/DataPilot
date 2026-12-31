"""Streaming JSONL / gzip log reader and timeline renderer for `datapilot logs`."""

from __future__ import annotations

import gzip
import json
import re
import zlib
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

__all__ = [
    "LogQueryFilter",
    "discover_log_files",
    "format_log_timeline",
    "query_log_records",
]

_PRIORITY_KEYS: tuple[str, ...] = (
    "request_id",
    "session_id",
    "actor",
    "path",
    "method",
    "mode",
    "role",
    "model",
    "step",
    "tool",
    "status",
    "status_code",
    "duration_ms",
    "row_count",
    "lane",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "error_type",
    "error",
)
_SKIP_INLINE_KEYS = frozenset({"ts", "level", "event", "logger", "exception"})
_LEVEL_BADGES: dict[str, str] = {
    "DEBUG": "DEBUG",
    "INFO": "INFO ",
    "WARNING": "WARN ",
    "WARN": "WARN ",
    "ERROR": "ERROR",
    "CRITICAL": "CRIT ",
}


@dataclass(frozen=True, slots=True)
class LogQueryFilter:
    """Filter criteria for streaming log timeline queries."""

    request_id: str | None = None
    session_id: str | None = None
    errors_only: bool = False
    level: str | None = None
    event: str | None = None
    min_ms: float | None = None
    days: int = 7
    limit: int = 100


def discover_log_files(
    log_dir: Path,
    *,
    stem: str = "app",
    days: int = 7,
    today: date | None = None,
) -> list[Path]:
    """Discover archived `.jsonl.gz` and live `.jsonl` files sorted chronologically."""
    if not log_dir.is_dir():
        return []

    ref_today = today if today is not None else datetime.now().astimezone().date()
    cutoff = ref_today - timedelta(days=days) if days > 0 else None
    archive_re = re.compile(
        rf"^{re.escape(stem)}\.(\d{{4}}-\d{{2}}-\d{{2}})(?:\.(\d+))?\.jsonl\.gz$"
    )
    active_name = f"{stem}.jsonl"

    ranked: list[tuple[tuple[int, date, int], Path]] = []
    for entry in log_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name == active_name:
            ranked.append(((1, date.max, 0), entry))
            continue
        match = archive_re.match(entry.name)
        if not match:
            continue
        try:
            file_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if cutoff is not None and file_date < cutoff:
            continue
        seq = int(match.group(2)) if match.group(2) is not None else 1_000_000
        ranked.append(((0, file_date, seq), entry))

    ranked.sort(key=lambda item: item[0])
    return [path for _, path in ranked]


def _iter_file_records(path: Path) -> Iterator[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else Path.open
    try:
        with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    yield parsed
    except (OSError, EOFError, zlib.error):
        return


def _matches_filter(record: Mapping[str, Any], filt: LogQueryFilter) -> bool:
    if filt.request_id is not None and str(record.get("request_id", "")) != filt.request_id:
        return False
    if filt.session_id is not None and str(record.get("session_id", "")) != filt.session_id:
        return False
    rec_level = str(record.get("level", "")).strip().upper()
    if filt.errors_only and rec_level not in ("WARNING", "WARN", "ERROR", "CRITICAL"):
        return False
    if filt.level is not None and rec_level != filt.level.strip().upper():
        return False
    if filt.event is not None:
        ev = str(record.get("event", ""))
        if filt.event.casefold() not in ev.casefold():
            return False
    if filt.min_ms is not None:
        raw_ms = record.get("duration_ms")
        if (
            not isinstance(raw_ms, (int, float))
            or isinstance(raw_ms, bool)
            or float(raw_ms) < filt.min_ms
        ):
            return False
    return True


def query_log_records(
    log_dir: Path,
    filt: LogQueryFilter,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Stream-filter JSONL and `.jsonl.gz` log files with bounded memory."""
    stem = "error" if (filt.errors_only and not filt.request_id and not filt.session_id) else "app"
    files = discover_log_files(log_dir, stem=stem, days=filt.days, today=today)
    if not files:
        return []

    limit = max(1, filt.limit)
    targeted_timeline = bool(filt.request_id or filt.session_id)
    if targeted_timeline:
        collected: list[dict[str, Any]] = []
        for path in files:
            for record in _iter_file_records(path):
                if _matches_filter(record, filt):
                    collected.append(record)
                    if len(collected) >= limit:
                        return collected
        return collected

    ring: deque[dict[str, Any]] = deque(maxlen=limit)
    for path in files:
        for record in _iter_file_records(path):
            if _matches_filter(record, filt):
                ring.append(record)
    return list(ring)


def _format_ts(raw_ts: Any) -> str:
    text = str(raw_ts or "").strip()
    if not text:
        return "-------------------"
    try:
        dt = datetime.fromisoformat(text)
        return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"
    except ValueError:
        return text[:23]


def _format_field_value(value: Any) -> str:
    if isinstance(value, str):
        compact = value.replace("\r", " ").replace("\n", " ")
        if any(ch.isspace() for ch in compact) or "=" in compact:
            return json.dumps(compact, ensure_ascii=False)
        return compact
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def format_log_timeline(records: Sequence[Mapping[str, Any]]) -> str:
    """Render matched log records into a readable timeline with indented multiline tracebacks."""
    lines: list[str] = []
    for rec in records:
        ts = _format_ts(rec.get("ts"))
        raw_lvl = str(rec.get("level", "INFO")).strip().upper()
        badge = _LEVEL_BADGES.get(raw_lvl, raw_lvl[:5].ljust(5))
        event = str(rec.get("event", ""))

        kv_parts: list[str] = []
        emitted: set[str] = set()
        for key in _PRIORITY_KEYS:
            if key in rec and rec[key] is not None:
                kv_parts.append(f"{key}={_format_field_value(rec[key])}")
                emitted.add(key)
        for key, value in rec.items():
            if key in _SKIP_INLINE_KEYS or key in emitted or value is None:
                continue
            kv_parts.append(f"{key}={_format_field_value(value)}")

        suffix = f"  {' '.join(kv_parts)}" if kv_parts else ""
        lines.append(f"{ts} [{badge}] {event:<26}{suffix}")

        exc_text = rec.get("exception")
        if isinstance(exc_text, str) and exc_text.strip():
            for tb_line in exc_text.rstrip().splitlines():
                lines.append(f"    {tb_line}")

    return "\n".join(lines)
