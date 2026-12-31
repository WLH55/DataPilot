"""Optional asyncio background patrol scheduler with PostgreSQL advisory locking."""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.data.parquet_store import ParquetStore
from datapilot.observability import bound_log_context, get_logger
from datapilot.semantic.assets import AssetType, DomainAsset
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore

logger = get_logger(__name__)

# Stable 64-bit PostgreSQL advisory lock key dedicated to semantic drift/watermark patrol.
PATROL_ADVISORY_LOCK_KEY = 6_410_285_901


@dataclass(frozen=True, slots=True)
class PatrolCycleSummary:
    """Outcome of a single advisory-locked background patrol tick."""

    acquired_lock: bool
    checked_tables: int = 0
    opened_issues: int = 0
    resolved_issues: int = 0
    refreshed_watermarks: int = 0
    cleaned_parquet_files: int = 0
    errors: tuple[str, ...] = ()


async def run_patrol_cycle_once(
    engine: AsyncEngine,
    warehouse_store: WarehouseSyncStore,
    asset_store: SemanticAssetStore,
    *,
    parquet_store: ParquetStore | None = None,
    lock_key: int = PATROL_ADVISORY_LOCK_KEY,
) -> PatrolCycleSummary:
    """Run drift patrol + watermark refresh once if PostgreSQL advisory lock is acquired."""
    patrol_id = f"patrol_{uuid4().hex[:12]}"
    started = time.perf_counter()
    with bound_log_context(request_id=patrol_id, path="scheduler:patrol"):
        async with engine.connect() as raw_conn:
            lock_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            acquired = bool(
                (
                    await lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(:key)"),
                        {"key": lock_key},
                    )
                ).scalar()
            )
            if not acquired:
                return PatrolCycleSummary(acquired_lock=False)

            checked_tables = 0
            opened_issues = 0
            resolved_issues = 0
            refreshed_watermarks = 0
            cleaned_parquet_files = 0
            errors: list[str] = []
            try:
                try:
                    patrol = await warehouse_store.patrol_schema_drift()
                    checked_tables = patrol.checked_tables
                    opened_issues = len(patrol.opened_issues)
                    resolved_issues = patrol.resolved_count
                except Exception as exc:  # pragma: no cover - defensive boundary for bg loop
                    logger.error(
                        "patrol.step.failed",
                        step="drift_patrol",
                        error=str(exc),
                        exc_info=True,
                    )
                    errors.append(f"drift_patrol: {exc}")

                try:
                    domains = await asset_store.list_assets(
                        asset_type=AssetType.DOMAIN,
                        include_disabled=False,
                    )
                except Exception as exc:  # pragma: no cover - defensive boundary for bg loop
                    logger.error(
                        "patrol.step.failed",
                        step="list_domains",
                        error=str(exc),
                        exc_info=True,
                    )
                    errors.append(f"list_domains: {exc}")
                    domains = []

                for dom in domains:
                    if not isinstance(dom.asset, DomainAsset) or not dom.asset.table_refs:
                        continue
                    try:
                        results = await warehouse_store.refresh_watermarks(
                            domain_code=dom.asset.code,
                        )
                        refreshed_watermarks += sum(1 for item in results if not item.skipped)
                    except Exception as exc:  # pragma: no cover - defensive boundary for bg loop
                        logger.error(
                            "patrol.step.failed",
                            step="watermarks",
                            domain_code=dom.asset.code,
                            error=str(exc),
                            exc_info=True,
                        )
                        errors.append(f"watermarks({dom.asset.code}): {exc}")

                if parquet_store is not None:
                    try:
                        cleaned_parquet_files = await asyncio.to_thread(parquet_store.sweep_expired)
                    except Exception as exc:  # pragma: no cover - defensive boundary for bg loop
                        logger.error(
                            "patrol.step.failed",
                            step="parquet_cleanup",
                            error=str(exc),
                            exc_info=True,
                        )
                        errors.append(f"parquet_cleanup: {exc}")
            finally:
                try:
                    unlocked = bool(
                        await asyncio.shield(
                            lock_conn.scalar(
                                text("SELECT pg_advisory_unlock(:key)"),
                                {"key": lock_key},
                            )
                        )
                    )
                    if not unlocked:
                        await lock_conn.invalidate()
                except BaseException:
                    await lock_conn.invalidate()
                    raise

        summary = PatrolCycleSummary(
            acquired_lock=True,
            checked_tables=checked_tables,
            opened_issues=opened_issues,
            resolved_issues=resolved_issues,
            refreshed_watermarks=refreshed_watermarks,
            cleaned_parquet_files=cleaned_parquet_files,
            errors=tuple(errors),
        )
        logger.info(
            "patrol.cycle.done",
            checked_tables=summary.checked_tables,
            opened_issues=summary.opened_issues,
            resolved_issues=summary.resolved_issues,
            refreshed_watermarks=summary.refreshed_watermarks,
            cleaned_parquet_files=summary.cleaned_parquet_files,
            error_count=len(summary.errors),
            duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
        return summary


class BackgroundPatrolScheduler:
    """Lifecycle-managed optional periodic patrol runner (default interval=0 disables it)."""

    def __init__(
        self,
        *,
        engine: AsyncEngine,
        warehouse_store: WarehouseSyncStore,
        asset_store: SemanticAssetStore,
        interval_minutes: int,
        parquet_store: ParquetStore | None = None,
    ) -> None:
        self._engine = engine
        self._warehouse_store = warehouse_store
        self._asset_store = asset_store
        self._interval_minutes = interval_minutes
        self._parquet_store = parquet_store
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the background loop only when interval_minutes > 0."""
        if self._interval_minutes <= 0 or self.is_running:
            return
        self._task = asyncio.create_task(self._loop(), name="datapilot-drift-patrol")

    async def stop(self) -> None:
        """Cancel and await the background loop cleanly on shutdown."""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        interval_sec = float(self._interval_minutes) * 60.0
        while True:
            await asyncio.sleep(interval_sec)
            try:
                await run_patrol_cycle_once(
                    self._engine,
                    self._warehouse_store,
                    self._asset_store,
                    parquet_store=self._parquet_store,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive loop isolation
                logger.error("patrol.loop.unexpected_error", error=str(exc), exc_info=True)
