"""Daily + size-capped gzip rotating file handler with fail-open disk resilience."""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

__all__ = ["DailySizeRotatingFileHandler"]

DEFAULT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_RETENTION_DAYS = 14


def _local_now() -> datetime:
    """Return current local wall-clock datetime (monkeypatch seam for deterministic tests)."""
    return datetime.now().astimezone()


def _split_stem_and_ext(filename: str) -> tuple[str, str]:
    path = Path(filename)
    if path.suffix:
        return path.stem, path.suffix
    return path.name, ""


class DailySizeRotatingFileHandler(logging.FileHandler):
    """Roll JSONL logs at local midnight or max_bytes, compressing rolled files to .gz."""

    def __init__(
        self,
        filename: str | os.PathLike[str],
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        encoding: str = "utf-8",
    ) -> None:
        self._max_bytes = max(0, int(max_bytes))
        self._retention_days = max(1, int(retention_days))
        resolved = Path(filename).resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._log_dir = resolved.parent
        self._stem, self._ext = _split_stem_and_ext(resolved.name)
        self._archive_re = re.compile(
            rf"^{re.escape(self._stem)}\.(\d{{4}}-\d{{2}}-\d{{2}})"
            rf"(?:\.(\d+))?{re.escape(self._ext)}\.gz$"
        )
        self._active_date = self._infer_initial_date(resolved)
        super().__init__(str(resolved), mode="a", encoding=encoding, delay=True)

    def _infer_initial_date(self, path: Path) -> date:
        try:
            stat = path.stat()
            if stat.st_size > 0:
                return datetime.fromtimestamp(stat.st_mtime).astimezone().date()
        except OSError:
            pass
        return _local_now().date()

    def _current_file_size(self) -> int:
        if self.stream is not None:
            try:
                self.stream.flush()
                return int(self.stream.tell())
            except OSError:
                pass
        try:
            return int(os.path.getsize(self.baseFilename))
        except OSError:
            return 0

    def _next_archive_path(self, archive_date: date, *, size_triggered: bool) -> Path:
        date_str = archive_date.isoformat()
        plain = self._log_dir / f"{self._stem}.{date_str}{self._ext}.gz"
        existing_seqs: list[int] = []
        try:
            for entry in self._log_dir.iterdir():
                match = self._archive_re.match(entry.name)
                if match and match.group(1) == date_str and match.group(2) is not None:
                    existing_seqs.append(int(match.group(2)))
        except OSError:
            pass

        if not size_triggered and not plain.exists() and not existing_seqs:
            return plain

        seq = max(existing_seqs, default=0) + 1
        candidate = self._log_dir / f"{self._stem}.{date_str}.{seq}{self._ext}.gz"
        while candidate.exists():
            seq += 1
            candidate = self._log_dir / f"{self._stem}.{date_str}.{seq}{self._ext}.gz"
        return candidate

    def _prune_expired_archives(self, today: date) -> None:
        cutoff = today - timedelta(days=self._retention_days)
        try:
            entries = list(self._log_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            match = self._archive_re.match(entry.name)
            if not match:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass

    def _do_rollover(self, archive_date: date, *, size_triggered: bool, today: date) -> None:
        if self.stream is not None:
            try:
                self.stream.flush()
            finally:
                self.stream.close()
                self.stream = None  # type: ignore[assignment]

        active_path = Path(self.baseFilename)
        if active_path.exists() and active_path.stat().st_size > 0:
            target_gz = self._next_archive_path(archive_date, size_triggered=size_triggered)
            rolling_tmp = active_path.with_name(f"{active_path.name}.rolling")
            gz_tmp = target_gz.with_name(f"{target_gz.name}.tmp")
            os.replace(active_path, rolling_tmp)
            try:
                with rolling_tmp.open("rb") as src, gzip.open(gz_tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(gz_tmp, target_gz)
            finally:
                if gz_tmp.exists():
                    gz_tmp.unlink(missing_ok=True)
                if rolling_tmp.exists():
                    if target_gz.exists():
                        rolling_tmp.unlink(missing_ok=True)
                    elif not active_path.exists():
                        # Restore active file if compression failed before producing archive.
                        os.replace(rolling_tmp, active_path)

        self._active_date = today
        self._prune_expired_archives(today)

    def _warn_stderr(self, message: str) -> None:
        try:
            sys.stderr.write(f"[datapilot.logging] {message}\n")
        except Exception:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        """Format and write record with daily/size rollover, failing open without dropping logs."""
        try:
            msg = self.format(record) + self.terminator
            encoded_len = len(msg.encode(self.encoding or "utf-8", errors="replace"))
            today = _local_now().date()

            try:
                if today > self._active_date:
                    self._do_rollover(self._active_date, size_triggered=False, today=today)
                elif self._max_bytes > 0:
                    current_size = self._current_file_size()
                    if current_size > 0 and (current_size + encoded_len) > self._max_bytes:
                        self._do_rollover(self._active_date, size_triggered=True, today=today)
            except OSError as exc:
                self._warn_stderr(f"File log rollover deferred ({self.baseFilename}): {exc}")

            try:
                if self.stream is None:
                    self.stream = self._open()
                self.stream.write(msg)
                self.flush()
            except OSError as exc:
                self._warn_stderr(f"File log write failed ({self.baseFilename}): {exc}")
                try:
                    sys.stderr.write(msg)
                except Exception:
                    pass
        except Exception:
            self.handleError(record)
