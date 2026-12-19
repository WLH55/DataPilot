"""Offline unit tests for WorkbenchStore: users, sessions, IDOR, snapshots, provenance, audit."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import structlog
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.auth import hash_password, hash_session_token
from datapilot.api.rbac import RlsScopeInput, RoleTableGrantRecord
from datapilot.api.store import (
    DatasourceAssetSummary,
    SemanticTableAssetSummary,
    WorkbenchStore,
)
from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.storage import ParquetStore
from datapilot.memory.lineage import LineageManager
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord


def _synthetic_pw(tag: str) -> str:
    return f"store-unit-{tag}-passphrase-2026"


class TestUserSessionAndPermissionLifecycle:
    async def test_registration_duplicate_approval_reject_and_status_revocation(self) -> None:
        store = WorkbenchStore()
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
        assert user.status == "pending_approval"
        assert "password_hash" not in user.model_dump()

        # Duplicate normalized email rejected with FailClosedError.
        with pytest.raises(FailClosedError) as dup_exc:
            await store.create_user(
                email="  alice@example.com ",
                display_name="Duplicate",
                password_hash=pw_hash,
            )
        assert dup_exc.value.code == "EMAIL_ALREADY_EXISTS"

        # Approve user with role and RLS scope.
        approved = await store.approve_user(
            user.id,
            approved_by="admin_1",
            dept_id="growth",
            role_ids=[role_with_grants.role.id],
            rls_scopes=[
                RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",))
            ],
        )
        assert approved.status == "active"
        assert approved.dept_id == "growth"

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

        # Rejecting another pending user also sets rejected status and logs optional reason.
        user2 = await store.create_user(
            email="bob@example.com",
            display_name="Bob",
            password_hash=pw_hash,
        )
        with structlog.testing.capture_logs() as cap_logs:
            rejected = await store.reject_user(
                user2.id, rejected_by="admin_1", reason="Department not verified"
            )
        assert rejected.status == "rejected"
        assert any(
            entry.get("event") == "admin.user_rejected"
            and entry.get("user_id") == user2.id
            and entry.get("reason") == "Department not verified"
            for entry in cap_logs
        )

        # Defense-in-depth [H4]: admin cannot revoke own admin privileges via approve/update.
        admin_user = await store.create_user(
            email="admin@example.com",
            display_name="Admin",
            password_hash=pw_hash,
            dept_id="platform",
            is_admin=True,
            status="active",
        )
        with pytest.raises(FailClosedError) as demote_approve_exc:
            await store.approve_user(
                admin_user.id,
                approved_by=admin_user.id,
                dept_id="platform",
                role_ids=[role_with_grants.role.id],
                is_admin=False,
            )
        assert demote_approve_exc.value.code == "CANNOT_REMOVE_OWN_ADMIN"

        with pytest.raises(FailClosedError) as demote_perm_exc:
            await store.update_user_permissions(
                admin_user.id,
                is_admin=False,
                actor_user_id=admin_user.id,
            )
        assert demote_perm_exc.value.code == "CANNOT_REMOVE_OWN_ADMIN"

        items, total = await store.list_users(status="rejected", search="bob")
        assert total == 1 and items[0].id == user2.id


class TestChatSessionsReportsAndIdor:
    async def test_session_turn_report_persistence_and_cross_user_idor_block(self) -> None:
        store = WorkbenchStore()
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
            requested_mode="deep",
            resolved_mode="deep",
            report_markdown="# US ROAS Trend\nSpend was 1200 USD.",
            risk_banner="Residual metric caveat noted by Self-Judge.",
            chart_blocks=[{"spec": {"chart_type": "line", "obj_id": "obj_1", "title": "ROAS"}}],
            chart_snapshots={"obj_1": {"columns": ["dt"], "rows": [{"dt": "2026-12-19"}]}},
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

        reports_a, total_reports_a = await store.list_reports(user_a.id)
        assert total_reports_a == 1
        assert reports_a[0].turn_id == turn1.id
        assert reports_a[0].chart_count == 1
        assert reports_a[0].has_risk_banner is True
        assert reports_a[0].risk_banner == "Residual metric caveat noted by Self-Judge."
        assert reports_a[0].has_snapshot is True

        # STRICT IDOR: user_b cannot read, update, append to, or delete user_a's resources.
        assert await store.get_chat_session(sess_a.session_id, user_id=user_b.id) is None
        assert (
            await store.update_chat_session(sess_a.session_id, user_id=user_b.id, title="hacked")
            is None
        )
        assert await store.list_session_turns(sess_a.session_id, user_id=user_b.id) == []
        assert await store.get_report_turn(turn1.id, user_id=user_b.id) is None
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

    async def test_pg_list_reports_projects_summary_without_jsonb_blobs(self) -> None:
        """[M2] Verify PG list_reports omits report_markdown & raw chart_snapshots_json blobs."""
        executed_sql: list[str] = []
        now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

        class _FakeResult:
            def __init__(
                self, scalar: Any = None, rows: list[dict[str, Any]] | None = None
            ) -> None:
                self._scalar = scalar
                self._rows = rows or []

            def scalar_one(self) -> Any:
                return self._scalar

            def mappings(self) -> _FakeResult:
                return self

            def all(self) -> list[dict[str, Any]]:
                return self._rows

        class _FakeConn:
            async def execute(self, stmt: Any) -> _FakeResult:
                compiled = str(stmt.compile(dialect=postgresql.dialect()))
                executed_sql.append(compiled)
                if len(executed_sql) == 1:
                    return _FakeResult(scalar=1)
                return _FakeResult(
                    rows=[
                        {
                            "id": "turn_pg_1",
                            "session_id": "sess_pg_1",
                            "trace_id": "tr_pg_1",
                            "question": "Check weekly spend",
                            "report_title": "Weekly Spend Report",
                            "summary_text": "Spend rose 12%.",
                            "resolved_mode": "deep",
                            "judge_status": "residual_warning",
                            "risk_banner": "Judge warning",
                            "chart_count": 2,
                            "has_snapshot": True,
                            "created_at": now,
                        }
                    ]
                )

        class _FakeEngine:
            @asynccontextmanager
            async def connect(self) -> AsyncIterator[_FakeConn]:
                yield _FakeConn()

        store = WorkbenchStore(engine=cast(AsyncEngine, _FakeEngine()))
        reports, total = await store.list_reports("user_pg", limit=20, offset=0)
        assert total == 1
        assert len(reports) == 1
        assert reports[0].turn_id == "turn_pg_1"
        assert reports[0].risk_banner == "Judge warning"
        assert reports[0].has_risk_banner is True
        assert reports[0].chart_count == 2
        assert reports[0].has_snapshot is True

        data_sql = executed_sql[1]
        assert "report_markdown" not in data_sql
        assert "jsonb_array_length(chat_turns.chart_blocks_json)" in data_sql
        assert "chat_turns.chart_snapshots_json != '{}'::jsonb" in data_sql
        assert "chat_turns.chart_snapshots_json," not in data_sql


class TestParquetSnapshotsProvenanceAndFallback:
    async def test_bounded_snapshots_provenance_and_live_to_snapshot_fallback(
        self, tmp_path: Path
    ) -> None:
        parquet_store = ParquetStore(tmp_path / "parquet")
        lineage_mgr = LineageManager()
        store = WorkbenchStore(
            parquet_store=parquet_store,
            lineage_manager=lineage_mgr,
            max_snapshot_rows=5,
            max_snapshot_cell_chars=24,
        )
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
            {
                "dt": date(2026, 12, day),
                "spend": Decimal("100.50") * day,
                "ctr": 0.125,
                "note": f"campaign-very-long-description-text-number-{day:02d}",
                "phone": f"1380000{day:04d}",
            }
            for day in range(1, 13)
        ]
        meta = parquet_store.write_rows(
            "obj_ads_001",
            ["dt", "spend", "ctr", "note", "phone"],
            rows,
            source_kind="warehouse",
            column_additivity={"spend": Additivity.ADDITIVE, "ctr": Additivity.NON_ADDITIVE},
        )
        now = datetime.now(UTC)
        await store.register_data_object(
            meta,
            session_id=sess_a.session_id,
            user_id=user_a.id,
            expires_at=now + timedelta(hours=24),
        )

        # 1. Bounded snapshot extraction caps rows at 5, clips cell chars at 24, and masks PII.
        snapshots = store.build_chart_snapshots(
            [meta],
            target_obj_ids=["obj_ads_001"],
            pii_columns_by_obj={"obj_ads_001": frozenset({"phone"})},
            now=now,
        )
        assert "obj_ads_001" in snapshots
        snap = snapshots["obj_ads_001"]
        assert snap["total_rows"] == 12
        assert len(snap["rows"]) == 5
        assert snap["truncated"] is True
        assert snap["rows"][0]["phone"] == "***"
        assert len(snap["rows"][0]["note"]) <= 24
        assert snap["rows"][0]["dt"] == "2026-12-01"
        assert snap["rows"][0]["spend"] == pytest.approx(100.5)

        # 2. 0-Token provenance matches real Parquet numbers and percentages.
        answer_md = "Day 1 spend was $100.50 with CTR 12.5% and total spend 7,839.00 USD."
        provenance = store.build_number_provenance(answer_md, [meta])
        tokens = {p.token for p in provenance}
        assert "$100.50" in tokens
        assert "12.5%" in tokens
        assert "7,839.00" in tokens
        assert all(p.obj_id == "obj_ads_001" for p in provenance)
        by_token = {p.token: p for p in provenance}
        assert by_token["$100.50"].column == "spend"
        assert by_token["12.5%"].column == "ctr"
        assert by_token["7,839.00"].column == "spend"
        assert by_token["7,839.00"].source == "obj_ads_001.spend.sum"

        turn = await store.save_chat_turn(
            session_id=sess_a.session_id,
            user_id=user_a.id,
            question="Show daily ad spend",
            resolved_mode="fast",
            report_markdown=answer_md,
            chart_blocks=[
                {"spec": {"chart_type": "line", "obj_id": "obj_ads_001", "title": "Ads"}}
            ],
            chart_snapshots=snapshots,
            provenance=provenance,
            active_obj_ids=["obj_ads_001"],
            now=now,
        )

        # 3. Live unexpired Parquet read returns paginated live rows (is_snapshot=False).
        live_page = await store.read_object_rows(
            "obj_ads_001", user_id=user_a.id, offset=2, limit=4, now=now + timedelta(hours=1)
        )
        assert live_page is not None
        assert live_page.is_snapshot is False
        assert live_page.total_rows == 12
        assert len(live_page.rows) == 4
        assert live_page.snapshot_created_at is None
        assert live_page.truncated is False

        # Past-end live offset returns empty slice without error.
        empty_page = await store.read_object_rows(
            "obj_ads_001", user_id=user_a.id, offset=50, limit=10, now=now + timedelta(hours=1)
        )
        assert empty_page is not None and empty_page.rows == []

        # 4. Cross-user IDOR blocked for BOTH live Parquet and snapshot fallback!
        assert (
            await store.read_object_rows(
                "obj_ads_001", user_id=user_b.id, now=now + timedelta(hours=1)
            )
            is None
        )
        assert (
            await store.read_object_rows(
                "obj_ads_001",
                user_id=user_b.id,
                turn_id=turn.id,
                now=now + timedelta(hours=48),
            )
            is None
        )

        # Path traversal obj_id rejected.
        assert await store.read_object_rows("../evil", user_id=user_a.id) is None

        # 5. After 24h TTL expiry, seamlessly falls back to saved snapshot (is_snapshot=True).
        expired_page = await store.read_object_rows(
            "obj_ads_001",
            user_id=user_a.id,
            turn_id=turn.id,
            offset=0,
            limit=10,
            now=now + timedelta(hours=30),
        )
        assert expired_page is not None
        assert expired_page.is_snapshot is True
        assert expired_page.total_rows == 12
        assert len(expired_page.rows) == 5
        assert expired_page.truncated is True
        assert expired_page.snapshot_created_at is not None

        # 6. Deleting Parquet file from disk also falls back cleanly even without turn_id!
        Path(meta.parquet_uri).unlink()
        deleted_fallback = await store.read_object_rows(
            "obj_ads_001", user_id=user_a.id, now=now + timedelta(hours=1)
        )
        assert deleted_fallback is not None
        assert deleted_fallback.is_snapshot is True
        assert len(deleted_fallback.rows) == 5

        # 7. LineageManager lookup works in memory mode without direct register_data_object.
        meta_lm = parquet_store.write_rows(
            "obj_lineage_only",
            ["country", "spend"],
            [{"country": "US", "spend": 42.0}],
            source_kind="warehouse",
        )
        await lineage_mgr.record_object(meta_lm, session_id=sess_a.session_id, user_id=user_a.id)
        lm_page = await store.read_object_rows("obj_lineage_only", user_id=user_a.id)
        assert lm_page is not None
        assert lm_page.is_snapshot is False
        assert lm_page.rows == [{"country": "US", "spend": 42.0}]
        assert await store.read_object_rows("obj_lineage_only", user_id=user_b.id) is None


class TestReadOnlyAdminQueries:
    async def test_audit_traces_sql_logs_datasources_and_semantic_tables(self) -> None:
        store = WorkbenchStore()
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

        # DatasourceAssetSummary strictly excludes password/credential fields.
        assert "encrypted_password" not in DatasourceAssetSummary.model_fields
        assert "password" not in DatasourceAssetSummary.model_fields
        store.add_memory_datasource_summary(
            DatasourceAssetSummary(
                id="ds_1",
                name="doris_prod",
                dialect="doris",
                host="127.0.0.1",
                port=9030,
                username="readonly",
                database="analytics",
                created_at=now,
                updated_at=now,
            )
        )
        ds_items, ds_total = await store.list_datasources_summary()
        assert ds_total == 1 and ds_items[0].name == "doris_prod"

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
