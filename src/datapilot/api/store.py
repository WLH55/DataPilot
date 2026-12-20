"""Unified PostgreSQL 17 facade composing AuthStore, RbacStore, and ChatStore."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.auth_store import (
    AuthStore,
    DemoAccountHint,
    UserSessionRecord,
)
from datapilot.api.chat_store import (
    ChatSessionRecord,
    ChatStore,
    ChatTurnRecord,
    ObjectRowsPayload,
    SemanticTableAssetSummary,
)
from datapilot.api.rbac_store import (
    RbacStore,
    RoleWithGrants,
)
from datapilot.data.storage import ParquetStore
from datapilot.memory.lineage import LineageManager


class WorkbenchStore(AuthStore, RbacStore, ChatStore):
    """PostgreSQL 17 (SQLAlchemy 2.0 Core) facade for auth, RBAC, chat, objects, and audit."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        parquet_store: ParquetStore | None = None,
        lineage_manager: LineageManager | None = None,
    ) -> None:
        self._engine = engine
        self._parquet_store = parquet_store
        self._lineage_manager = lineage_manager


__all__ = [
    "AuthStore",
    "ChatSessionRecord",
    "ChatStore",
    "ChatTurnRecord",
    "DemoAccountHint",
    "ObjectRowsPayload",
    "RbacStore",
    "RoleWithGrants",
    "SemanticTableAssetSummary",
    "UserSessionRecord",
    "WorkbenchStore",
]
