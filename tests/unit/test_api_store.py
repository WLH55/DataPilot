"""Offline unit tests for WorkbenchStore: users, sessions, IDOR, snapshots, provenance, audit."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from datapilot.api.auth import hash_password, hash_session_token
from datapilot.api.rbac import RlsScopeInput, RoleTableGrantRecord
from datapilot.api.store import (
    SemanticTableAssetSummary,
)
from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.storage import ParquetStore
from datapilot.memory.lineage import LineageManager
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord
from tests.unit.fake_store import FakeWorkbenchStore


def _synthetic_pw(tag: str) -> str:
    return f"store-unit-{tag}-passphrase-2026"


class TestUserSessionAndPermissionLifecycle:
    async def test_registration_duplicate_approval_reject_and_status_revocation(self) -> None:
        store = FakeWorkbenchStore()
        role_with_grants = await store.upsert_role(
            role_key="growth_analyst",
            display_name="Growth Analyst",
            table_grants=[
                RoleTableGrantRecord(
                    table_fqn="analytics.fact_ads",
                    allowed_columns=("dt", "country", "spend"),
                    required_rls_columns=("country",),
                )
            ],
        )
        pw_hash = hash_password(_synthetic_pw("u1"))
        user = await store.create_user(
            email="Alice@Example.COM",
            display_name="Alice",
            password_hash=pw_hash,
            requested_dept="growth",
            apply_reason="Need ROAS dashboard",
        )
        assert user.email == "alice@example.com"
        assert user.status == "active"
        assert "password_hash" not in user.model_dump()

        # Duplicate normalized email rejected with FailClosedError.
        with pytest.raises(FailClosedError) as dup_exc:
            await store.create_user(
                email="  alice@example.com ",
                display_name="Duplicate",
                password_hash=pw_hash,
            )
        assert dup_exc.value.code == "EMAIL_ALREADY_EXISTS"

        # Bind role and RLS scope via update_user_permissions.
        updated = await store.update_user_permissions(
            user.id,
            dept_id="growth",
            role_ids=[role_with_grants.role.id],
            rls_scopes=[
                RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",))
            ],
        )
        assert updated.status == "active"
        assert updated.dept_id == "growth"

        ctx = await store.resolve_user_context_for_user(user.id)
        assert "analytics.fact_ads" in ctx.table_grants

        # Unknown role ID fails cleanly.
        with pytest.raises(RecoverableToolError) as role_exc:
            await store.update_user_permissions(user.id, role_ids=["nonexistent_role"])
        assert role_exc.value.code == "ROLE_NOT_FOUND"

        # Duplicate RLS scopes fail cleanly.
        with pytest.raises(RecoverableToolError) as scope_exc:
            await store.set_user_rls_scopes(
                user.id,
                [
                    RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",)),
                    RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("UK",)),
                ],
            )
        assert scope_exc.value.code == "DUPLICATE_RLS_SCOPE"

        # Session stores SHA-256 hash only and revokes immediately when user is disabled.
        now = datetime.now(UTC)
        raw_token, sess = await store.create_session(user.id, ttl_hours=24, now=now)
        assert sess.token_hash == hash_session_token(raw_token)
        assert sess.token_hash != raw_token
        resolved = await store.get_session_user(raw_token, now=now + timedelta(hours=1))
        assert resolved is not None and resolved[0].id == user.id
        # Expired session rejected.
        assert await store.get_session_user(raw_token, now=now + timedelta(hours=25)) is None

        # Self-disable blocked when actor matches target.
        with pytest.raises(FailClosedError) as self_exc:
            await store.update_user_status(user.id, status="disabled", actor_user_id=user.id)
        assert self_exc.value.code == "CANNOT_DISABLE_SELF"

        # Admin disabling target revokes active session immediately.
        await store.update_user_status(user.id, status="disabled", actor_user_id="admin_1")
        assert await store.get_session_user(raw_token, now=now + timedelta(hours=1)) is None

        # Defense-in-depth [H4]: admin cannot revoke own admin privileges via update.
        admin_user = await store.create_user(
            email="admin@example.com",
            display_name="Admin",
            password_hash=pw_hash,
            dept_id="platform",
            is_admin=True,
            status="active",
        )
        with pytest.raises(FailClosedError) as demote_perm_exc:
            await store.update_user_permissions(
                admin_user.id,
                is_admin=False,
                actor_user_id=admin_user.id,
            )
        assert demote_perm_exc.value.code == "CANNOT_REMOVE_OWN_ADMIN"

        items, total = await store.list_users(status="disabled", search="alice")
        assert total == 1 and items[0].id == user.id


class TestChatSessionsReportsAndIdor:
    async def test_session_turn_report_persistence_and_cross_user_idor_block(self) -> None:
        store = FakeWorkbenchStore()
        pw_hash = hash_password(_synthetic_pw("chat"))
        user_a = await store.create_user(
            email="a@example.com", display_name="A", password_hash=pw_hash, status="active"
        )
        user_b = await store.create_user(
            email="b@example.com", display_name="B", password_hash=pw_hash, status="active"
        )

        t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
        sess_a = await store.create_chat_session(
            user_id=user_a.id, dept_id="growth", last_mode="deep", now=t0
        )

        # Persist interrupt state and clear it on completion.
        interrupted = await store.update_chat_session(
            sess_a.session_id,
            user_id=user_a.id,
            status="interrupted",
            pending_interrupt_json={"kind": "outline_approval", "objective": "Analyze ROAS"},
            now=t0 + timedelta(seconds=5),
        )
        assert interrupted is not None
        assert interrupted.pending_interrupt_json == {
            "kind": "outline_approval",
            "objective": "Analyze ROAS",
        }

        turn1 = await store.save_chat_turn(
            session_id=sess_a.session_id,
            user_id=user_a.id,
            question="Analyze US ROAS trend",
            requested_mode="standard",
            resolved_mode="standard",
            report_title="US ROAS Trend",
            report_markdown="# US ROAS Trend\nSpend was 1200 USD.",
            chart_blocks=[{"spec": {"chart_type": "line", "obj_id": "obj_1", "title": "ROAS"}}],
            now=t0 + timedelta(seconds=10),
        )
        assert turn1.turn_index == 1
        assert turn1.is_report is True
        assert turn1.report_title == "US ROAS Trend"

        # Pending interrupt automatically cleared when turn saved.
        refreshed = await store.get_chat_session(sess_a.session_id, user_id=user_a.id)
        assert refreshed is not None
        assert refreshed.pending_interrupt_json is None
        assert refreshed.status == "active"

        turn2 = await store.save_chat_turn(
            session_id=sess_a.session_id,
            user_id=user_a.id,
            question="Quick scalar check",
            requested_mode="fast",
            resolved_mode="fast",
            report_markdown="Total spend is 1200.",
            now=t0 + timedelta(seconds=20),
        )
        assert turn2.turn_index == 2
        assert turn2.is_report is False

        # STRICT IDOR: user_b cannot read, update, append to, or delete user_a's resources.
        assert await store.get_chat_session(sess_a.session_id, user_id=user_b.id) is None
        assert (
            await store.update_chat_session(sess_a.session_id, user_id=user_b.id, title="hacked")
            is None
        )
        assert await store.list_session_turns(sess_a.session_id, user_id=user_b.id) == []
        assert await store.delete_chat_session(sess_a.session_id, user_id=user_b.id) is False
        with pytest.raises(FailClosedError) as idor_exc:
            await store.save_chat_turn(
                session_id=sess_a.session_id,
                user_id=user_b.id,
                question="Injected turn",
            )
        assert idor_exc.value.code == "SESSION_OWNERSHIP_VIOLATION"

        # Owning user can delete session (cascading turns).
        assert await store.delete_chat_session(sess_a.session_id, user_id=user_a.id) is True
        assert await store.list_session_turns(sess_a.session_id, user_id=user_a.id) == []


class TestLiveParquetObjectReader:
    async def test_live_parquet_read_idor_and_object_expired(self, tmp_path: Path) -> None:
        parquet_store = ParquetStore(tmp_path / "parquet")
        lineage_mgr = LineageManager()
        store = FakeWorkbenchStore(parquet_store=parquet_store, lineage_manager=lineage_mgr)
        pw_hash = hash_password(_synthetic_pw("snap"))
        user_a = await store.create_user(
            email="owner@example.com", display_name="Owner", password_hash=pw_hash, status="active"
        )
        user_b = await store.create_user(
            email="intruder@example.com",
            display_name="Intruder",
            password_hash=pw_hash,
            status="active",
        )
        sess_a = await store.create_chat_session(user_id=user_a.id, dept_id="growth")
        rows = [
            {"dt": date(2026, 12, day), "spend": Decimal("100.50") * day} for day in range(1, 13)
        ]
        meta = parquet_store.write_rows(
            "obj_ads_001",
            ["dt", "spend"],
            rows,
            source_kind="warehouse",
            column_additivity={"spend": Additivity.ADDITIVE},
        )
        now = datetime.now(UTC)
        await store.register_data_object(
            meta,
            session_id=sess_a.session_id,
            user_id=user_a.id,
            expires_at=now + timedelta(hours=24),
        )

        # Live read returns paginated rows
        live_page = await store.read_object_rows(
            "obj_ads_001", user_id=user_a.id, offset=2, limit=4, now=now + timedelta(hours=1)
        )
        assert live_page is not None
        assert live_page.total_rows == 12
        assert len(live_page.rows) == 4

        # Cross-user IDOR and path traversal return None
        assert await store.read_object_rows("obj_ads_001", user_id=user_b.id) is None
        assert await store.read_object_rows("../evil", user_id=user_a.id) is None

        # After TTL expiry -> OBJECT_EXPIRED
        with pytest.raises(FailClosedError) as exc_ttl:
            await store.read_object_rows(
                "obj_ads_001", user_id=user_a.id, now=now + timedelta(hours=30)
            )
        assert exc_ttl.value.code == "OBJECT_EXPIRED"

        # Deleted Parquet -> OBJECT_EXPIRED
        Path(meta.parquet_uri).unlink()
        with pytest.raises(FailClosedError) as exc_missing:
            await store.read_object_rows(
                "obj_ads_001", user_id=user_a.id, now=now + timedelta(hours=1)
            )
        assert exc_missing.value.code == "OBJECT_EXPIRED"

        # LineageManager lookup works in memory mode without direct register_data_object
        meta_lm = parquet_store.write_rows(
            "obj_lineage_only",
            ["country", "spend"],
            [{"country": "US", "spend": 42.0}],
            source_kind="warehouse",
        )
        await lineage_mgr.record_object(meta_lm, session_id=sess_a.session_id, user_id=user_a.id)
        lm_page = await store.read_object_rows("obj_lineage_only", user_id=user_a.id)
        assert lm_page is not None
        assert lm_page.rows == [{"country": "US", "spend": 42.0}]
        assert await store.read_object_rows("obj_lineage_only", user_id=user_b.id) is None


class TestReadOnlyAdminQueries:
    async def test_audit_traces_sql_logs_datasources_and_semantic_tables(self) -> None:
        store = FakeWorkbenchStore()
        now = datetime.now(UTC)

        store.add_memory_sql_audit_log(
            SqlAuditRecord(
                id="log_1",
                trace_id="tr_1",
                user_id="u1",
                dialect="mysql",
                raw_sql="SELECT 1",
                decision="allowed",
                created_at=now,
            )
        )
        store.add_memory_sql_audit_log(
            SqlAuditRecord(
                id="log_2",
                trace_id="tr_2",
                user_id="u2",
                dialect="doris",
                raw_sql="DROP TABLE x",
                decision="blocked",
                block_gate="read_only",
                block_code="WRITE_FORBIDDEN",
                created_at=now + timedelta(seconds=1),
            )
        )
        blocked, blocked_total = await store.list_sql_audit_logs(decision="blocked")
        assert blocked_total == 1 and blocked[0].id == "log_2"

        store.add_memory_audit_trace(
            AuditTraceRecord(
                trace_id="tr_1",
                user_id="u1",
                mode="deep",
                status="ok",
                total_tokens=1500,
                started_at=now,
            )
        )
        traces, trace_total = await store.list_audit_traces(mode="deep")
        assert trace_total == 1 and traces[0].total_tokens == 1500

        store.add_memory_semantic_table_summary(
            SemanticTableAssetSummary(
                id="tbl_1",
                datasource_id="ds_1",
                dialect="doris",
                table_fqn="analytics.fact_ads",
                display_name="Ad Spend Fact",
                status="certified",
                column_count=12,
                updated_at=now,
            )
        )
        store.add_memory_semantic_table_summary(
            SemanticTableAssetSummary(
                id="tbl_2",
                datasource_id="ds_1",
                dialect="doris",
                table_fqn="hr.payroll",
                display_name="Payroll",
                status="draft",
                column_count=8,
                updated_at=now,
            )
        )
        tbl_items, tbl_total = await store.list_semantic_tables_summary(
            table_fqns={"ANALYTICS.FACT_ADS"}
        )
        assert tbl_total == 1 and tbl_items[0].table_fqn == "analytics.fact_ads"
