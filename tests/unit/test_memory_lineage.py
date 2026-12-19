"""Offline L1 unit tests for src/datapilot/memory/ (DataObject lineage & scoped preferences)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import Additivity, ColumnMeta, DataObjectMeta, LogicalDataType
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.memory import (
    InvalidationPlan,
    LineageManager,
    LineageRecord,
    LineageStatus,
    PreferenceManager,
    PreferenceScope,
    PreferenceSourceLevel,
    PreferenceStatus,
    UserPreference,
    plan_invalidation,
    resolve_preferences,
    validate_preference_key,
)


def _make_meta(
    obj_id: str,
    *,
    upstream_ids: tuple[str, ...] = (),
    created_at: datetime | None = None,
    filter_signature: str = "",
) -> DataObjectMeta:
    ts = created_at or datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    return DataObjectMeta(
        obj_id=obj_id,
        source_kind="duckdb" if upstream_ids else "warehouse",
        upstream_ids=upstream_ids,
        filter_signature=filter_signature,
        parquet_uri=f"/tmp/datapilot/{obj_id}.parquet",
        columns=(
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(
                name="revenue",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
        ),
        row_count=42,
        created_at=ts,
    )


def _make_record(
    obj_id: str,
    *,
    upstream_ids: tuple[str, ...] = (),
    created_at: datetime | None = None,
    ttl_hours: int = 24,
    status: LineageStatus = LineageStatus.ACTIVE,
    stale_reason: str | None = None,
    session_id: str = "sess-1",
    user_id: str = "user-1",
) -> LineageRecord:
    ts = created_at or datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    meta = _make_meta(obj_id, upstream_ids=upstream_ids, created_at=ts)
    return LineageRecord(
        meta=meta,
        session_id=session_id,
        user_id=user_id,
        status=status,
        stale_reason=stale_reason,
        expires_at=ts + timedelta(hours=ttl_hours),
    )


class _StubMappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def one(self) -> dict[str, Any]:
        return self._rows[0]

    def one_or_none(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _StubResult:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> _StubMappingsResult:
        return _StubMappingsResult(self._rows)


class _StubAsyncConnection:
    def __init__(self, engine: _StubAsyncEngine) -> None:
        self._engine = engine

    async def execute(self, stmt: Any, params: Mapping[str, Any] | None = None) -> _StubResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        bound = dict(compiled.params)
        if params:
            bound.update(params)
        self._engine.executed.append((str(compiled), bound))
        return self._engine.next_results.pop(0)


class _StubAsyncEngine:
    """Offline stub compiling every SQLAlchemy Core statement with PostgreSQL dialect."""

    def __init__(self, results: list[_StubResult] | None = None) -> None:
        self.next_results: list[_StubResult] = list(results or [])
        self.executed: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield _StubAsyncConnection(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield _StubAsyncConnection(self)


def test_plan_invalidation_partial_dag_reuse_and_transitive_staleness() -> None:
    base_time = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    records = [
        _make_record("obj_1", created_at=base_time),
        _make_record("obj_2", created_at=base_time),
        _make_record("obj_3", upstream_ids=("obj_1", "obj_2"), created_at=base_time),
        _make_record("obj_4", upstream_ids=("obj_3",), created_at=base_time),
    ]

    plan = plan_invalidation(
        records,
        changed_obj_ids=("obj_2",),
        now=base_time + timedelta(hours=2),
    )

    assert plan == InvalidationPlan(
        reusable_ids=("obj_1",),
        stale_ids=("obj_2", "obj_3", "obj_4"),
        reasons={
            "obj_2": "modified",
            "obj_3": "upstream_stale:obj_2",
            "obj_4": "upstream_stale:obj_3",
        },
    )
    assert plan_invalidation([], changed_obj_ids=("obj_1",)) == InvalidationPlan()


def test_plan_invalidation_handles_cycles_and_missing_upstreams_safely() -> None:
    base_time = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    cyclic = [
        _make_record("obj_a", upstream_ids=("obj_b",), created_at=base_time),
        _make_record("obj_b", upstream_ids=("obj_a",), created_at=base_time),
        _make_record("obj_self", upstream_ids=("obj_self",), created_at=base_time),
        _make_record("obj_ext", upstream_ids=("missing_upstream",), created_at=base_time),
    ]

    clean_plan = plan_invalidation(cyclic, now=base_time + timedelta(hours=1))
    assert clean_plan.reusable_ids == ("obj_a", "obj_b", "obj_self", "obj_ext")
    assert clean_plan.stale_ids == ()

    changed_plan = plan_invalidation(
        cyclic,
        changed_obj_ids=("obj_a", "missing_upstream"),
        now=base_time + timedelta(hours=1),
    )
    assert changed_plan.reusable_ids == ("obj_self",)
    assert changed_plan.stale_ids == ("obj_a", "obj_b", "obj_ext")
    assert changed_plan.reasons == {
        "obj_a": "modified",
        "obj_b": "upstream_stale:obj_a",
        "obj_ext": "upstream_stale:missing_upstream",
    }


def test_plan_invalidation_ttl_expiry_cross_day_and_prior_stale_status() -> None:
    day1 = datetime(2026, 5, 10, 22, 0, tzinfo=UTC)
    day2_early = datetime(2026, 5, 11, 2, 0, tzinfo=UTC)  # 4h later, next UTC day
    day2_expired = day1 + timedelta(hours=24)  # exact 24h TTL boundary

    records = [
        _make_record("obj_root", created_at=day1, ttl_hours=24),
        _make_record("obj_child", upstream_ids=("obj_root",), created_at=day2_early, ttl_hours=24),
    ]

    # Cross-day staleness triggers even before 24h TTL when enabled, and propagates downstream.
    cross_day_plan = plan_invalidation(records, now=day2_early, mark_cross_day_stale=True)
    assert cross_day_plan.reusable_ids == ()
    assert cross_day_plan.stale_ids == ("obj_root", "obj_child")
    assert cross_day_plan.reasons == {
        "obj_root": "cross_day",
        "obj_child": "upstream_stale:obj_root",
    }

    # Disabling cross-day check preserves both objects within their 24h TTL.
    same_ttl_plan = plan_invalidation(records, now=day2_early, mark_cross_day_stale=False)
    assert same_ttl_plan.reusable_ids == ("obj_root", "obj_child")
    assert same_ttl_plan.stale_ids == ()

    # At exact 24h TTL boundary, obj_root expires and invalidates obj_child.
    expired_plan = plan_invalidation(records, now=day2_expired, mark_cross_day_stale=False)
    assert expired_plan.stale_ids == ("obj_root", "obj_child")
    assert expired_plan.reasons == {
        "obj_root": "ttl_expired",
        "obj_child": "upstream_stale:obj_root",
    }

    # Timezone-aware (+08:00) calendar day boundary is evaluated in `now`'s timezone.
    tz_plus8 = timezone(timedelta(hours=8))
    bj_night = datetime(2026, 5, 10, 23, 30, tzinfo=tz_plus8)
    bj_next_morning = datetime(2026, 5, 11, 0, 30, tzinfo=tz_plus8)
    bj_plan = plan_invalidation(
        [_make_record("obj_bj", created_at=bj_night)],
        now=bj_next_morning,
        mark_cross_day_stale=True,
    )
    assert bj_plan.stale_ids == ("obj_bj",)
    assert bj_plan.reasons == {"obj_bj": "cross_day"}

    # Already-stale and already-expired statuses propagate downstream and keep their reasons.
    prior_records = [
        _make_record(
            "obj_stale",
            created_at=day1,
            status=LineageStatus.STALE,
            stale_reason="manual_refresh",
        ),
        _make_record("obj_down", upstream_ids=("obj_stale",), created_at=day1),
        _make_record("obj_exp", created_at=day1, status=LineageStatus.EXPIRED),
    ]
    prior_plan = plan_invalidation(prior_records, now=day1 + timedelta(minutes=5))
    assert prior_plan.stale_ids == ("obj_stale", "obj_down", "obj_exp")
    assert prior_plan.reasons == {
        "obj_stale": "manual_refresh",
        "obj_down": "upstream_stale:obj_stale",
        "obj_exp": "expired",
    }


async def test_lineage_manager_in_memory_lifecycle_invalidation_and_purge() -> None:
    with pytest.raises(ValueError, match="default_ttl_hours"):
        LineageManager(default_ttl_hours=0)

    manager = LineageManager(default_ttl_hours=24)
    t0 = datetime(2026, 5, 10, 8, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="ttl_hours"):
        await manager.record_object(
            _make_meta("bad_ttl", created_at=t0), session_id="s1", ttl_hours=0
        )

    rec1 = await manager.record_object(
        _make_meta("obj_1", created_at=t0), session_id="s1", user_id="u1"
    )
    rec2 = await manager.record_object(
        _make_meta("obj_2", created_at=t0), session_id="s1", user_id="u1", ttl_hours=6
    )
    await manager.record_object(
        _make_meta("obj_3", upstream_ids=("obj_1", "obj_2"), created_at=t0 + timedelta(minutes=1)),
        session_id="s1",
        user_id="u1",
    )
    await manager.record_object(
        _make_meta("obj_other_session", created_at=t0), session_id="s2", user_id="u2"
    )

    assert rec1.expires_at == t0 + timedelta(hours=24)
    assert rec2.expires_at == t0 + timedelta(hours=6)

    s1_objects = await manager.list_session_objects("s1")
    assert [rec.meta.obj_id for rec in s1_objects] == ["obj_1", "obj_2", "obj_3"]

    # After 6h, obj_2 expires, obj_3 becomes stale, and obj_1 stays active.
    plan = await manager.apply_invalidation("s1", now=t0 + timedelta(hours=6))
    assert plan.reusable_ids == ("obj_1",)
    assert plan.stale_ids == ("obj_2", "obj_3")

    refreshed = {rec.meta.obj_id: rec for rec in await manager.list_session_objects("s1")}
    assert refreshed["obj_1"].status is LineageStatus.ACTIVE
    assert refreshed["obj_2"].status is LineageStatus.EXPIRED
    assert refreshed["obj_2"].stale_reason == "ttl_expired"
    assert refreshed["obj_3"].status is LineageStatus.STALE
    assert refreshed["obj_3"].stale_reason == "upstream_stale:obj_2"

    # Purging at t0+6h deletes only expired obj_2, preserving active obj_1, stale obj_3, and s2.
    purged = await manager.purge_expired(now=t0 + timedelta(hours=6))
    assert purged == 1
    assert [rec.meta.obj_id for rec in await manager.list_session_objects("s1")] == [
        "obj_1",
        "obj_3",
    ]
    assert [rec.meta.obj_id for rec in await manager.list_session_objects("s2")] == [
        "obj_other_session"
    ]


async def test_lineage_manager_pg_core_sql_compilation_and_persistence() -> None:
    t0 = datetime(2026, 5, 10, 8, 0, tzinfo=UTC)
    columns_payload = [
        {"name": "dt", "data_type": "temporal", "additivity": "none"},
        {"name": "revenue", "data_type": "numeric", "additivity": "additive"},
    ]
    row_obj1 = {
        "obj_id": "obj_1",
        "session_id": "s1",
        "user_id": "u1",
        "source_kind": "warehouse",
        "upstream_ids": [],
        "filter_signature": "dt>=2026-05-01",
        "parquet_uri": "/tmp/datapilot/obj_1.parquet",
        "columns_json": columns_payload,
        "row_count": 42,
        "status": "active",
        "stale_reason": None,
        "created_at": t0,
        "expires_at": t0 + timedelta(hours=24),
    }
    row_obj2 = {
        **row_obj1,
        "obj_id": "obj_2",
        "source_kind": "duckdb",
        "upstream_ids": ["obj_1"],
        "parquet_uri": "/tmp/datapilot/obj_2.parquet",
    }

    stub = _StubAsyncEngine(
        [
            _StubResult(rows=[row_obj1]),  # record_object upsert RETURNING
            _StubResult(rows=[row_obj1, row_obj2]),  # list_session_objects
            _StubResult(rows=[row_obj1, row_obj2]),  # apply_invalidation SELECT
            _StubResult(rowcount=1),  # apply_invalidation UPDATE obj_1
            _StubResult(rowcount=1),  # apply_invalidation UPDATE obj_2
            _StubResult(rowcount=2),  # purge_expired DELETE
        ]
    )
    manager = LineageManager(cast(AsyncEngine, stub), default_ttl_hours=24)

    saved = await manager.record_object(
        _make_meta("obj_1", created_at=t0, filter_signature="dt>=2026-05-01"),
        session_id="s1",
        user_id="u1",
    )
    assert saved.meta.obj_id == "obj_1"
    assert "ON CONFLICT (obj_id) DO UPDATE" in stub.executed[0][0]

    listed = await manager.list_session_objects("s1")
    assert [rec.meta.obj_id for rec in listed] == ["obj_1", "obj_2"]

    plan = await manager.apply_invalidation(
        "s1",
        changed_obj_ids=("obj_1",),
        now=t0 + timedelta(hours=1),
    )
    assert plan.stale_ids == ("obj_1", "obj_2")
    assert plan.reasons == {"obj_1": "modified", "obj_2": "upstream_stale:obj_1"}

    purged = await manager.purge_expired(now=t0 + timedelta(hours=25))
    assert purged == 2
    assert "DELETE FROM data_objects" in stub.executed[-1][0]


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "metric.roas",
        "METRIC.gmv",
        "metrics.retention_d7",
        "certified_metric.ltv",
        "enterprise_metric.arpu",
        "rls.region",
        "rls:tenant_id",
        "rls/country",
        "rls",
        "rls_policy.default",
        "security.allow_write",
        "permission.tables",
        "permissions.all",
        "acl.bypass",
        "pii.unmask",
        "guardrail.disable_partition",
        "guardrails.read_only",
        "rbac.role",
        "  RLS.country  ",
        # Delimiter / whitespace bypass attempts (OCR finding #4 regressions)
        ".metric.roas",
        "/rls/tenant",
        ":security:bypass",
        "metric .roas",
        "metric\t.roas",
        "display.rls.region",
        "user.security_level",
        "dept:pii_unmask",
        "foo/acl/bar",
        "foo:rbac-override",
        # Reserved underscore / hyphen prefixes
        "metric_roas",
        "metric-roas",
        "rls_policy_override",
        "security_bypass",
        "pii_unmask",
        "rbac_admin",
        "acl_grant",
        "permission_override",
        "guardrail_off",
        "certified_metric_ltv",
        "enterprise_metric_gmv",
    ],
)
async def test_preference_blocks_enterprise_metric_and_security_rls_overrides(
    forbidden_key: str,
) -> None:
    manager = PreferenceManager()

    with pytest.raises(FailClosedError) as exc_propose:
        await manager.propose(
            PreferenceScope.USER,
            "u1",
            forbidden_key,
            "override_attempt",
        )
    assert exc_propose.value.code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"

    with pytest.raises(FailClosedError) as exc_load:
        await manager.load_active_preferences(
            "u1",
            current_instructions={forbidden_key: "override_attempt"},
        )
    assert exc_load.value.code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"

    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    tainted = UserPreference(
        id="pref-bad",
        scope=PreferenceScope.USER,
        owner_id="u1",
        preference_key=forbidden_key,
        preference_value="bad",
        status=PreferenceStatus.ACTIVE,
        created_at=t0,
        confirmed_at=t0,
        last_used_at=t0,
        updated_at=t0,
    )
    with pytest.raises(FailClosedError) as exc_resolve:
        resolve_preferences([tainted])
    assert exc_resolve.value.code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"


def test_validate_preference_key_normalizes_case_and_enforces_identifier_grammar() -> None:
    assert validate_preference_key("  Default_Currency  ") == "default_currency"
    assert validate_preference_key("Display.Currency") == "display.currency"
    assert validate_preference_key("Chart.Default_Type") == "chart.default_type"
    assert validate_preference_key("display/number-format") == "display/number-format"
    assert validate_preference_key("ui:theme_v2") == "ui:theme_v2"
    with pytest.raises(ValueError, match="preference_key"):
        validate_preference_key("   ")


@pytest.mark.parametrize(
    "malformed_key",
    [
        ".display.currency",
        "display.currency.",
        "/display/currency",
        "display/currency/",
        ":display",
        "display:",
        "display..currency",
        "display .currency",
        "display currency",
        "display\tcurrency",
        "_display",
        "-display",
        "display;drop",
    ],
)
async def test_preference_rejects_malformed_identifier_grammar_fail_closed(
    malformed_key: str,
) -> None:
    manager = PreferenceManager()
    with pytest.raises(FailClosedError) as exc_info:
        await manager.propose(PreferenceScope.USER, "u1", malformed_key, "val")
    assert exc_info.value.code == "INVALID_PREFERENCE_KEY"


async def test_preference_manager_normalizes_mixed_case_for_superseding_and_resolution() -> None:
    manager = PreferenceManager(dormancy_days=90)
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)

    dept = await manager.propose(
        PreferenceScope.DEPARTMENT, "dept-1", "Display.Currency", "USD", now=t0
    )
    assert dept.preference_key == "display.currency"
    await manager.confirm(dept.id, now=t0)

    p1 = await manager.propose(PreferenceScope.USER, "u1", "Display.Currency", "CNY", now=t0)
    assert p1.preference_key == "display.currency"
    await manager.confirm(p1.id, now=t0 + timedelta(minutes=1))

    # Mixed-case variant must collide and supersede prior active key cleanly.
    p2 = await manager.propose(
        PreferenceScope.USER, "u1", "display.currency", "EUR", now=t0 + timedelta(minutes=2)
    )
    await manager.confirm(p2.id, now=t0 + timedelta(minutes=3))

    reloaded_p1 = await manager.get(p1.id)
    assert reloaded_p1 is not None
    assert reloaded_p1.status is PreferenceStatus.SUPERSEDED
    assert reloaded_p1.superseded_by == p2.id

    # Mixed-case current instruction overrides stored lowercase user/department preference.
    resolved = await manager.load_active_preferences(
        "u1",
        "dept-1",
        current_instructions={"DISPLAY.CURRENCY": "JPY"},
        now=t0 + timedelta(minutes=4),
    )
    assert len(resolved) == 1
    assert resolved[0].preference_key == "display.currency"
    assert resolved[0].preference_value == "JPY"
    assert resolved[0].source_level is PreferenceSourceLevel.CURRENT_INSTRUCTION


def test_resolve_preferences_enforces_strict_priority_and_ignores_inactive() -> None:
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    dept_pref = UserPreference(
        id="p-dept",
        scope=PreferenceScope.DEPARTMENT,
        owner_id="dept-growth",
        preference_key="default_granularity",
        preference_value="monthly",
        description="Department default",
        status=PreferenceStatus.ACTIVE,
        created_at=t0,
        confirmed_at=t0,
        last_used_at=t0,
        updated_at=t0,
    )
    dept_only = UserPreference(
        id="p-dept-only",
        scope=PreferenceScope.DEPARTMENT,
        owner_id="dept-growth",
        preference_key="default_currency",
        preference_value="USD",
        description="Dept currency",
        status=PreferenceStatus.ACTIVE,
        created_at=t0,
        confirmed_at=t0,
        last_used_at=t0,
        updated_at=t0,
    )
    user_pref = UserPreference(
        id="p-user",
        scope=PreferenceScope.USER,
        owner_id="u1",
        preference_key="default_granularity",
        preference_value="weekly",
        description="User override",
        status=PreferenceStatus.ACTIVE,
        created_at=t0,
        confirmed_at=t0,
        last_used_at=t0,
        updated_at=t0,
    )
    proposed_user = UserPreference(
        id="p-proposed",
        scope=PreferenceScope.USER,
        owner_id="u1",
        preference_key="default_currency",
        preference_value="CNY",
        status=PreferenceStatus.PROPOSED,
        created_at=t0,
        confirmed_at=None,
        last_used_at=t0,
        updated_at=t0,
    )
    dormant_user = UserPreference(
        id="p-dormant",
        scope=PreferenceScope.USER,
        owner_id="u1",
        preference_key="chart_theme",
        preference_value="dark",
        status=PreferenceStatus.DORMANT,
        created_at=t0,
        confirmed_at=t0,
        last_used_at=t0,
        updated_at=t0,
    )

    # Without current instruction: USER > DEPARTMENT; proposed & dormant ignored.
    without_instr = {
        item.preference_key: item
        for item in resolve_preferences(
            [dept_pref, dept_only, user_pref, proposed_user, dormant_user]
        )
    }
    assert set(without_instr) == {"default_currency", "default_granularity"}
    assert without_instr["default_granularity"].preference_value == "weekly"
    assert without_instr["default_granularity"].source_level is PreferenceSourceLevel.USER
    assert without_instr["default_granularity"].preference_id == "p-user"
    assert without_instr["default_currency"].preference_value == "USD"
    assert without_instr["default_currency"].source_level is PreferenceSourceLevel.DEPARTMENT

    # With current instruction: CURRENT_INSTRUCTION > USER > DEPARTMENT.
    with_instr = {
        item.preference_key: item
        for item in resolve_preferences(
            [dept_pref, dept_only, user_pref],
            current_instructions={"default_granularity": "daily", "top_n": 10},
        )
    }
    assert with_instr["default_granularity"].preference_value == "daily"
    assert (
        with_instr["default_granularity"].source_level is PreferenceSourceLevel.CURRENT_INSTRUCTION
    )
    assert with_instr["default_granularity"].preference_id is None
    assert with_instr["top_n"].preference_value == 10
    assert with_instr["top_n"].source_level is PreferenceSourceLevel.CURRENT_INSTRUCTION


async def test_preference_manager_propose_confirm_supersede_deactivate_delete() -> None:
    with pytest.raises(ValueError, match="dormancy_days"):
        PreferenceManager(dormancy_days=0)

    manager = PreferenceManager(dormancy_days=90)
    t0 = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)

    # Proposed preferences are NOT returned until explicitly confirmed.
    p1 = await manager.propose(
        PreferenceScope.USER,
        "u1",
        "default_breakdown",
        "country",
        description="Break down by country",
        now=t0,
    )
    assert p1.status is PreferenceStatus.PROPOSED
    assert p1.confirmed_at is None
    assert await manager.load_active_preferences("u1", now=t0) == []

    # Confirming activates p1.
    p1_active = await manager.confirm(p1.id, now=t0 + timedelta(minutes=5))
    assert p1_active.status is PreferenceStatus.ACTIVE
    assert p1_active.confirmed_at == t0 + timedelta(minutes=5)
    assert p1_active.last_used_at == t0 + timedelta(minutes=5)

    # Proposing & confirming a replacement for the same (scope, owner_id, key) supersedes p1.
    p2 = await manager.propose(
        PreferenceScope.USER,
        "u1",
        "default_breakdown",
        "channel",
        description="Switch breakdown to channel",
        now=t0 + timedelta(hours=1),
    )
    p2_active = await manager.confirm(p2.id, now=t0 + timedelta(hours=1, minutes=5))
    assert p2_active.status is PreferenceStatus.ACTIVE

    p1_after = await manager.get(p1.id)
    assert p1_after is not None
    assert p1_after.status is PreferenceStatus.SUPERSEDED
    assert p1_after.superseded_by == p2.id

    # Re-confirming a superseded preference or unknown ID fails cleanly.
    with pytest.raises(RecoverableToolError) as exc_sup:
        await manager.confirm(p1.id, now=t0 + timedelta(hours=2))
    assert exc_sup.value.code == "PREFERENCE_SUPERSEDED"

    with pytest.raises(RecoverableToolError) as exc_missing:
        await manager.confirm("non-existent-id", now=t0 + timedelta(hours=2))
    assert exc_missing.value.code == "PREFERENCE_NOT_FOUND"

    # Active retrieval returns only p2.
    loaded = await manager.load_active_preferences("u1", now=t0 + timedelta(hours=2))
    assert len(loaded) == 1
    assert loaded[0].preference_id == p2.id
    assert loaded[0].preference_value == "channel"

    # Deactivate marks active pref dormant without disturbing superseded history.
    assert await manager.deactivate(p1.id, now=t0 + timedelta(hours=3)) is False
    p1_still_sup = await manager.get(p1.id)
    assert p1_still_sup is not None and p1_still_sup.status is PreferenceStatus.SUPERSEDED
    assert await manager.deactivate(p2.id, now=t0 + timedelta(hours=3)) is True
    assert await manager.deactivate(p2.id, now=t0 + timedelta(hours=3)) is False
    p2_dormant = await manager.get(p2.id)
    assert p2_dormant is not None and p2_dormant.status is PreferenceStatus.DORMANT
    assert await manager.load_active_preferences("u1", now=t0 + timedelta(hours=4)) == []

    # Delete removes records permanently.
    assert await manager.delete(p2.id) is True
    assert await manager.delete(p2.id) is False
    assert await manager.get(p2.id) is None


async def test_preference_manager_90_day_auto_dormancy_and_last_used_touch() -> None:
    manager = PreferenceManager(dormancy_days=90)
    day0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    p_used = await manager.confirm(
        (await manager.propose(PreferenceScope.USER, "u1", "used_key", "v1", now=day0)).id,
        now=day0,
    )
    p_cold = await manager.confirm(
        (await manager.propose(PreferenceScope.USER, "u1", "cold_key", "v2", now=day0)).id,
        now=day0,
    )
    p_dept_overridden = await manager.confirm(
        (
            await manager.propose(
                PreferenceScope.DEPARTMENT, "dept-1", "used_key", "dept_v", now=day0
            )
        ).id,
        now=day0,
    )

    # At day 89, p_used is refreshed while p_cold is overridden by current_instructions.
    day89 = day0 + timedelta(days=89)
    res_day89 = await manager.load_active_preferences(
        "u1",
        "dept-1",
        current_instructions={"cold_key": "one_off"},
        now=day89,
    )
    by_key_89 = {item.preference_key: item for item in res_day89}
    assert by_key_89["used_key"].preference_id == p_used.id
    assert by_key_89["cold_key"].preference_id is None

    # p_used gets last_used_at refreshed; overridden p_cold & p_dept_overridden stay untouched.
    used_89 = await manager.get(p_used.id)
    cold_89 = await manager.get(p_cold.id)
    dept_89 = await manager.get(p_dept_overridden.id)
    assert used_89 is not None and used_89.last_used_at == day89
    assert cold_89 is not None and cold_89.last_used_at == day0
    assert dept_89 is not None and dept_89.last_used_at == day0

    # At day 90, untouched prefs auto-transition to dormant while p_used stays active.
    day90 = day0 + timedelta(days=90)
    res_day90 = await manager.load_active_preferences("u1", "dept-1", now=day90)
    assert [item.preference_key for item in res_day90] == ["used_key"]
    cold_90 = await manager.get(p_cold.id)
    dept_90 = await manager.get(p_dept_overridden.id)
    used_90 = await manager.get(p_used.id)
    assert cold_90 is not None and cold_90.status is PreferenceStatus.DORMANT
    assert dept_90 is not None and dept_90.status is PreferenceStatus.DORMANT
    assert used_90 is not None and used_90.status is PreferenceStatus.ACTIVE


async def test_preference_manager_scoped_isolation_and_max_items_bound() -> None:
    manager = PreferenceManager(dormancy_days=90)
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)

    async def _activate(
        scope: PreferenceScope, owner: str, key: str, value: Any, offset_m: int
    ) -> None:
        ts = t0 + timedelta(minutes=offset_m)
        pref = await manager.propose(scope, owner, key, value, now=ts)
        await manager.confirm(pref.id, now=ts)

    await _activate(PreferenceScope.USER, "u1", "u_pref_old", 1, 1)
    await _activate(PreferenceScope.USER, "u1", "u_pref_new", 2, 2)
    await _activate(PreferenceScope.DEPARTMENT, "dept-a", "d_pref_1", "a1", 3)
    await _activate(PreferenceScope.DEPARTMENT, "dept-a", "d_pref_2", "a2", 4)
    # Other user and other department MUST NEVER leak.
    await _activate(PreferenceScope.USER, "u2", "other_user_secret", "nope", 5)
    await _activate(PreferenceScope.DEPARTMENT, "dept-b", "other_dept_secret", "nope", 6)

    # Without department_id, only u1 preferences are loaded.
    user_only = await manager.load_active_preferences("u1", now=t0 + timedelta(hours=1))
    assert {item.preference_key for item in user_only} == {"u_pref_old", "u_pref_new"}

    # With department_id="dept-a", other user and dept-b are strictly isolated.
    scoped = await manager.load_active_preferences("u1", "dept-a", now=t0 + timedelta(hours=1))
    assert {item.preference_key for item in scoped} == {
        "d_pref_1",
        "d_pref_2",
        "u_pref_new",
        "u_pref_old",
    }

    # Bounded by max_items=3: prioritizes CURRENT_INSTRUCTION > USER > DEPARTMENT (recent first).
    bounded = await manager.load_active_preferences(
        "u1",
        "dept-a",
        current_instructions={"turn_override": True},
        max_items=3,
        now=t0 + timedelta(hours=2),
    )
    assert len(bounded) == 3
    assert {item.preference_key for item in bounded} == {
        "turn_override",
        "u_pref_new",
        "u_pref_old",
    }

    with pytest.raises(ValueError, match="max_items"):
        await manager.load_active_preferences("u1", max_items=0)


async def test_preference_manager_pg_core_sql_ordering_and_partial_unique_safety() -> None:
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=UTC)
    proposed_row = {
        "id": "pref-2",
        "scope": "user",
        "owner_id": "u1",
        "preference_key": "default_currency",
        "preference_value": "EUR",
        "description": "Euro",
        "status": "proposed",
        "superseded_by": None,
        "created_at": t0,
        "confirmed_at": None,
        "last_used_at": t0,
        "updated_at": t0,
    }
    active_row = {
        **proposed_row,
        "status": "active",
        "confirmed_at": t0 + timedelta(minutes=1),
        "last_used_at": t0 + timedelta(minutes=1),
        "updated_at": t0 + timedelta(minutes=1),
    }

    stub = _StubAsyncEngine(
        [
            _StubResult(rows=[proposed_row]),  # propose INSERT RETURNING
            _StubResult(rows=[proposed_row]),  # confirm SELECT FOR UPDATE
            _StubResult(rowcount=1),  # confirm UPDATE prior active -> superseded
            _StubResult(rows=[active_row]),  # confirm UPDATE target -> active RETURNING
            _StubResult(rowcount=0),  # load_active_preferences dormancy sweep UPDATE
            _StubResult(rows=[active_row]),  # load_active_preferences bounded SELECT
            _StubResult(rowcount=1),  # load_active_preferences touch last_used_at UPDATE
            _StubResult(rows=[active_row]),  # get SELECT
            _StubResult(rowcount=1),  # deactivate UPDATE
            _StubResult(rowcount=1),  # delete DELETE
        ]
    )
    manager = PreferenceManager(cast(AsyncEngine, stub), dormancy_days=90)

    proposed = await manager.propose(
        PreferenceScope.USER, "u1", "Default_Currency", "EUR", description="Euro", now=t0
    )
    assert proposed.id == "pref-2"
    assert stub.executed[0][1]["preference_key"] == "default_currency"

    confirmed = await manager.confirm("pref-2", now=t0 + timedelta(minutes=1))
    assert confirmed.status is PreferenceStatus.ACTIVE

    # Verify confirm() executed: SELECT FOR UPDATE -> supersede prior active -> activate target.
    confirm_sqls = [sql for sql, _ in stub.executed[1:4]]
    assert "FOR UPDATE" in confirm_sqls[0]
    assert "UPDATE user_preferences SET status=" in confirm_sqls[1]
    assert "lower(user_preferences.preference_key)" in confirm_sqls[1]
    assert stub.executed[2][1]["status"] == "superseded"
    assert stub.executed[2][1]["superseded_by"] == "pref-2"
    assert stub.executed[3][1]["status"] == "active"
    assert stub.executed[3][1]["preference_key"] == "default_currency"

    resolved = await manager.load_active_preferences(
        "u1",
        "dept-1",
        max_items=10,
        now=t0 + timedelta(days=5),
    )
    assert len(resolved) == 1
    assert resolved[0].preference_value == "EUR"

    # Verify scoped query uses LIMIT (max_items * 2 = 20) and zero vector distance operators.
    load_select_sql, load_select_params = stub.executed[5]
    limit_match = re.search(r"LIMIT %\(([^)]+)\)s", load_select_sql)
    assert limit_match is not None
    assert load_select_params[limit_match.group(1)] == 20
    assert "<=>" not in load_select_sql

    assert (await manager.get("pref-2")) is not None
    assert await manager.deactivate("pref-2", now=t0 + timedelta(days=6)) is True
    assert await manager.delete("pref-2") is True
