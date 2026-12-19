"""Offline unit tests for PreferenceManager.list_scoped_preferences (in-memory + PG SQL)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.memory.models import PreferenceScope, PreferenceStatus
from datapilot.memory.preferences import PreferenceManager


class TestListScopedPreferences:
    async def test_memory_filtering_ordering_limit_and_isolation(self) -> None:
        mgr = PreferenceManager()
        t0 = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)

        p_u1_active = await mgr.propose(
            PreferenceScope.USER,
            "u1",
            "chart.default_theme",
            "light",
            description="Light theme",
            now=t0,
        )
        p_u1_active = await mgr.confirm(p_u1_active.id, now=t0 + timedelta(minutes=1))

        p_u1_proposed = await mgr.propose(
            PreferenceScope.USER,
            "u1",
            "display.currency",
            "USD",
            description="Prefer USD",
            now=t0 + timedelta(minutes=2),
        )

        p_u1_dormant = await mgr.propose(
            PreferenceScope.USER,
            "u1",
            "display.timezone",
            "UTC",
            now=t0 + timedelta(minutes=3),
        )
        await mgr.deactivate(p_u1_dormant.id, now=t0 + timedelta(minutes=4))

        # Other user and department preferences must stay isolated.
        await mgr.propose(PreferenceScope.USER, "u2", "display.currency", "EUR", now=t0)
        p_dept = await mgr.propose(
            PreferenceScope.DEPARTMENT,
            "growth",
            "display.date_granularity",
            "day",
            now=t0 + timedelta(minutes=5),
        )
        p_dept = await mgr.confirm(p_dept.id, now=t0 + timedelta(minutes=6))

        # Filter active + proposed for u1, ordered by updated_at desc.
        visible_u1 = await mgr.list_scoped_preferences(
            PreferenceScope.USER,
            "u1",
            statuses=(PreferenceStatus.ACTIVE, PreferenceStatus.PROPOSED),
        )
        assert [p.id for p in visible_u1] == [p_u1_proposed.id, p_u1_active.id]

        # None returns all statuses for u1 newest-updated first, respecting limit.
        all_u1 = await mgr.list_scoped_preferences(PreferenceScope.USER, "u1", limit=2)
        assert [p.id for p in all_u1] == [p_u1_dormant.id, p_u1_proposed.id]

        # Empty statuses sequence short-circuits to [].
        assert await mgr.list_scoped_preferences(PreferenceScope.USER, "u1", statuses=()) == []

        # Department scope returns only active dept preferences.
        dept_active = await mgr.list_scoped_preferences(
            PreferenceScope.DEPARTMENT,
            "growth",
            statuses=(PreferenceStatus.ACTIVE,),
        )
        assert [p.id for p in dept_active] == [p_dept.id]

        with pytest.raises(ValueError):
            await mgr.list_scoped_preferences(PreferenceScope.USER, "u1", limit=0)
        with pytest.raises(ValueError):
            await mgr.list_scoped_preferences(PreferenceScope.USER, "   ")

    async def test_pg_query_projection_filtering_and_ordering(self) -> None:
        compiled_queries: list[str] = []
        now = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)

        class _FakeResult:
            def mappings(self) -> _FakeResult:
                return self

            def all(self) -> list[dict[str, Any]]:
                return [
                    {
                        "id": "pref_pg_1",
                        "scope": "user",
                        "owner_id": "u_pg",
                        "preference_key": "display.currency",
                        "preference_value": "USD",
                        "description": "USD display",
                        "status": "active",
                        "superseded_by": None,
                        "created_at": now,
                        "confirmed_at": now,
                        "last_used_at": now,
                        "updated_at": now,
                    }
                ]

        class _FakeConn:
            async def execute(self, stmt: Any) -> _FakeResult:
                compiled_queries.append(str(stmt.compile(dialect=postgresql.dialect())))
                return _FakeResult()

        class _FakeEngine:
            @asynccontextmanager
            async def connect(self) -> AsyncIterator[_FakeConn]:
                yield _FakeConn()

        mgr = PreferenceManager(engine=cast(AsyncEngine, _FakeEngine()))
        items = await mgr.list_scoped_preferences(
            PreferenceScope.USER,
            "u_pg",
            statuses=(PreferenceStatus.ACTIVE, PreferenceStatus.PROPOSED),
            limit=25,
        )
        assert len(items) == 1
        assert items[0].id == "pref_pg_1"
        assert items[0].status is PreferenceStatus.ACTIVE
        assert len(compiled_queries) == 1
        sql = compiled_queries[0]
        assert "user_preferences.scope =" in sql
        assert "user_preferences.owner_id =" in sql
        assert "user_preferences.status IN" in sql
        assert "ORDER BY user_preferences.updated_at DESC" in sql
        assert "LIMIT" in sql
