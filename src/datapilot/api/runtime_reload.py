"""Synchronized runtime hot-reload for warehouse adapters and 4-role LLM settings."""

from __future__ import annotations

import asyncio
from typing import Any

from datapilot.core.security import CredentialCipher
from datapilot.data import DorisAdapter, MySQLAdapter, WarehouseAdapter
from datapilot.db.datasources import DatasourceRecord, DatasourceRepository
from datapilot.db.llm_configs import LlmConfigRepository
from datapilot.llm import LlmRouter, LlmSettings


def build_adapter_for_record(
    record: DatasourceRecord,
    cipher: CredentialCipher,
) -> WarehouseAdapter:
    """Instantiate the read-only adapter corresponding to a persisted datasource record."""
    conn_cfg = record.to_connection_config()
    if record.dialect == "doris":
        return DorisAdapter(conn_cfg, cipher)
    return MySQLAdapter(conn_cfg, cipher)


class RuntimeReloader:
    """Thread/task-safe hot-reloader updating active adapters and LlmRouter without restart."""

    def __init__(
        self,
        *,
        adapters: dict[str, WarehouseAdapter],
        tool_deps: Any | None = None,
        datasource_repo: DatasourceRepository | None = None,
        cipher: CredentialCipher | None = None,
        llm_config_repo: LlmConfigRepository | None = None,
        llm_router: LlmRouter | None = None,
        env_llm_settings: LlmSettings | None = None,
    ) -> None:
        self._adapters = adapters
        self._tool_deps = tool_deps
        self._datasource_repo = datasource_repo
        self._cipher = cipher
        self._llm_config_repo = llm_config_repo
        self._llm_router = llm_router
        self._env_llm_settings = env_llm_settings or LlmSettings()
        self._lock = asyncio.Lock()

    async def reload_datasources(self) -> dict[str, WarehouseAdapter]:
        """Rebuild all active Doris/MySQL adapters from PostgreSQL and swap in-place."""
        async with self._lock:
            if self._datasource_repo is None or self._cipher is None:
                return dict(self._adapters)
            records = await self._datasource_repo.list_all(active_only=True)
            refreshed: dict[str, WarehouseAdapter] = {}
            for rec in records:
                refreshed[rec.id] = build_adapter_for_record(rec, self._cipher)
            self._adapters.clear()
            self._adapters.update(refreshed)
            if self._tool_deps is not None:
                self._tool_deps.default_datasource_id = records[0].id if records else "default"
            return dict(self._adapters)

    async def reload_models(self) -> LlmSettings:
        """Reload effective PG-over-env LlmSettings and hot-swap LlmRouter clients."""
        async with self._lock:
            if self._llm_config_repo is None or self._llm_router is None:
                return (
                    self._llm_router.settings
                    if self._llm_router is not None
                    else self._env_llm_settings
                )
            effective = await self._llm_config_repo.build_effective_settings(self._env_llm_settings)
            await self._llm_router.reload_settings(effective)
            return effective


__all__ = ["RuntimeReloader", "build_adapter_for_record"]
