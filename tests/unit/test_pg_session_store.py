"""Unit and PostgreSQL storage tests for PgSessionStore and compute_access_scope_hash."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import (
    ChatMessage,
    ChatToolCall,
    ColumnDisplayMeta,
    DataObjectMeta,
    JudgeReview,
    PendingAsk,
    SessionState,
    SessionTurnRecord,
)
from datapilot.core.errors import ConflictError, ForbiddenError, NotFoundError
from datapilot.db.tables import agent_sessions, agent_turns
from datapilot.memory import PgSessionStore
from datapilot.semantic.retriever import AccessScope, compute_access_scope_hash


def test_compute_access_scope_hash_canonical_and_sensitive() -> None:
    s1 = AccessScope(
        allowed_table_refs=frozenset({"b", "a"}),
        can_view_masked=True,
        can_view_confidential=False,
        rls_filters={"Project_ID": ("2", "1"), "project_id": ("1", "3")},
        rls_bypass=False,
    )
    s2 = AccessScope(
        allowed_table_refs=frozenset({"a", "b"}),
        can_view_masked=True,
        can_view_confidential=False,
        rls_filters={"project_id": ("3", "2", "1")},
        rls_bypass=False,
    )
    s_narrow = AccessScope(
        allowed_table_refs=frozenset({"a", "b"}),
        can_view_masked=True,
        can_view_confidential=False,
        rls_filters={"project_id": ("1",)},
        rls_bypass=False,
    )
    assert compute_access_scope_hash(s1) == compute_access_scope_hash(s2)
    assert compute_access_scope_hash(s1) != compute_access_scope_hash(s_narrow)


async def test_pg_session_store_roundtrip_optimistic_lock_and_ownership(
    pg_engine: AsyncEngine,
) -> None:
    store = PgSessionStore(pg_engine)
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    scope_hash = compute_access_scope_hash(AccessScope(rls_filters={"project_id": ("1",)}))

    assert await store.load("missing_session") is None

    # Turn 1 save (version 0 -> 1)
    col = ColumnDisplayMeta(
        key="cost",
        display_name="花费 (USD)",
        source_kind="metric",
        lane="green",
        unit="USD",
        metric_code="cost",
        additivity="additive",
    )
    obj1 = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT SUM(cost) AS cost FROM t",
        columns=(col,),
        row_count=1,
        lane="green",
        parquet_uri="sess_pg_1/obj_1.parquet",
        referenced_tables=("mysql_main:tianji_bi.ads_daily",),
        domain_code="investment_analysis",
        source_kind="warehouse",
        is_truncated=False,
        datasource_code="mysql_main",
        watermark_snapshot={"mysql_main:tianji_bi.ads_daily": "2026-06-14"},
        access_scope_hash=scope_hash,
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    state = SessionState(
        session_id="sess_pg_1",
        actor="alice",
        domain_code="investment_analysis",
        status="completed",
        version=0,
        access_scope_hash=scope_hash,
        visible_table_refs=["mysql_main:tianji_bi.ads_daily"],
        messages=[
            ChatMessage(role="system", content="sys"),
            ChatMessage(role="user", content="Q1"),
            ChatMessage(
                role="assistant",
                content=None,
                tool_calls=(
                    ChatToolCall(
                        id="tc1",
                        name="run_warehouse_sql",
                        arguments='{"sql":"SELECT 1"}',
                        extra_content={"thought_signature": "sig_abc"},
                    ),
                ),
                reasoning_content="thinking",
            ),
            ChatMessage(
                role="tool", content='{"status":"ok"}', tool_call_id="tc1", name="run_warehouse_sql"
            ),
            ChatMessage(role="assistant", content="A1"),
        ],
        data_objects=[obj1],
        pending_turn=SessionTurnRecord(
            turn_index=1,
            user_question="Q1",
            assistant_answer="A1",
            grounding_severity="pass",
            produced_obj_ids=("obj_1",),
            tool_trace=({"step": 1, "tool": "run_warehouse_sql", "status": "ok"},),
            token_usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            created_at=now,
        ),
    )
    await store.save(state)
    assert state.version == 1
    assert state.turn_count == 1
    assert state.pending_turn is None

    # Concurrent insert with version=0 raises ConflictError
    dup_create = SessionState(session_id="sess_pg_1", actor="alice", version=0)
    with pytest.raises(ConflictError):
        await store.save(dup_create)

    # Load by 2 concurrent readers -> writer A succeeds (v1->v2), writer B gets ConflictError
    loaded_a = await store.load("sess_pg_1")
    loaded_b = await store.load("sess_pg_1")
    assert loaded_a is not None and loaded_b is not None
    assert loaded_a.version == 1
    assert loaded_a.messages[2].tool_calls[0].extra_content == {"thought_signature": "sig_abc"}
    assert loaded_a.data_objects[0].watermark_snapshot == {
        "mysql_main:tianji_bi.ads_daily": "2026-06-14"
    }

    obj2 = DataObjectMeta(
        obj_id="obj_2",
        sql="SELECT cost FROM obj_1",
        columns=(col,),
        row_count=1,
        lane="yellow",
        yellow_reasons=("DuckDB 衍生",),
        parquet_uri="sess_pg_1/obj_2.parquet",
        parent_obj_ids=("obj_1",),
        referenced_tables=("mysql_main:tianji_bi.ads_daily",),
        domain_code="investment_analysis",
        source_kind="duckdb",
        access_scope_hash=scope_hash,
        created_at=now + timedelta(minutes=5),
        expires_at=now - timedelta(minutes=1),
    )
    loaded_a.data_objects.append(obj2)
    loaded_a.pending_turn = SessionTurnRecord(
        turn_index=2,
        user_question="Q2",
        assistant_answer="A2",
        produced_obj_ids=("obj_2",),
        created_at=now + timedelta(minutes=5),
    )
    await store.save(loaded_a)
    assert loaded_a.version == 2
    assert loaded_a.turn_count == 2

    with pytest.raises(ConflictError):
        await store.save(loaded_b)

    # Read-only session detail enforces actor ownership and returns lossless turns + objects
    detail = await store.get_session_detail("sess_pg_1", actor="alice")
    assert detail.version == 2
    assert len(detail.turns) == 2
    assert [t.user_question for t in detail.turns] == ["Q1", "Q2"]
    assert [o.obj_id for o in detail.data_objects] == ["obj_1", "obj_2"]
    assert detail.data_objects[1].parent_obj_ids == ("obj_1",)

    with pytest.raises(ForbiddenError):
        await store.get_session_detail("sess_pg_1", actor="bob")
    with pytest.raises(NotFoundError):
        await store.get_session_detail("does_not_exist", actor="alice")

    # Deleting agent_sessions cascades cleanly to turns & objects
    async with pg_engine.begin() as conn:
        await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id == "sess_pg_1"))
    assert await store.load("sess_pg_1") is None


async def test_alembic_rev_0007_upgrade_downgrade_roundtrip(
    migrated_pg_url: str,
    pg_engine: AsyncEngine,
) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    repo_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrated_pg_url)

    async def _inspect_rev_0007() -> tuple[set[str], bool]:
        async with pg_engine.connect() as conn:
            cols = set(
                (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'agent_turns' "
                            "AND column_name IN ('report_blocks', 'frozen_objects')"
                        )
                    )
                ).scalars()
            )
            idx_exists = bool(
                await conn.scalar(
                    text(
                        "SELECT EXISTS ("
                        "  SELECT 1 FROM pg_indexes "
                        "  WHERE tablename = 'agent_turns' "
                        "    AND indexname = 'ix_agent_turns_reports_session_created'"
                        ")"
                    )
                )
            )
            return cols, idx_exists

    # 1. Verify head (0007) has both columns and partial index.
    cols_head, idx_head = await _inspect_rev_0007()
    assert cols_head == {"report_blocks", "frozen_objects"}
    assert idx_head is True

    # 2. Downgrade to 0006 -> columns & partial index removed cleanly.
    command.downgrade(cfg, "0006")
    try:
        cols_down, idx_down = await _inspect_rev_0007()
        assert cols_down == set()
        assert idx_down is False
    finally:
        # 3. Always restore head (0007) so subsequent tests see the latest schema.
        command.upgrade(cfg, "head")

    cols_up, idx_up = await _inspect_rev_0007()
    assert cols_up == {"report_blocks", "frozen_objects"}
    assert idx_up is True

    # Verify JSONB defaults on plain insert into agent_turns.
    async with pg_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO agent_sessions (session_id, actor) VALUES ('sess_0007', 'alice')")
        )
        row = (
            await conn.execute(
                text(
                    "INSERT INTO agent_turns "
                    "(session_id, turn_index, user_question, assistant_answer) "
                    "VALUES ('sess_0007', 1, 'q', 'a') "
                    "RETURNING report_blocks, frozen_objects"
                )
            )
        ).one()
        assert row[0] == []
        assert row[1] == {}
        await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id == "sess_0007"))


async def test_pg_session_store_frozen_reports_history_and_column_meta_compat(
    pg_engine: AsyncEngine,
) -> None:
    from datapilot.core.contracts import serialize_column_display_meta

    col_full = ColumnDisplayMeta(
        key="cost",
        display_name="花费 (USD)",
        source_kind="metric",
        lane="green",
        unit="USD",
        additivity="additive",
        value_type="numeric",
        semantic_role="measure",
    )

    # PG roundtrip for report_blocks, frozen_objects, list_sessions, list_reports,
    # load_frozen_object, and delete_session with actor isolation.
    store = PgSessionStore(pg_engine)
    base_ts = datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
    sids = ["sess_hist_a1", "sess_hist_a2", "sess_hist_bob"]
    async with pg_engine.begin() as conn:
        await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id.in_(sids)))

    try:
        # Alice session 1: Turn 1 text-only, Turn 2 report (obj_1), Turn 3 report (obj_2)
        st1 = SessionState(
            session_id="sess_hist_a1",
            actor="alice",
            domain_code="investment_analysis",
            status="completed",
            version=0,
            data_objects=[
                DataObjectMeta(
                    obj_id="obj_1",
                    sql="SELECT 1",
                    columns=(col_full,),
                    row_count=1,
                    created_at=base_ts,
                )
            ],
            pending_turn=SessionTurnRecord(
                turn_index=1,
                user_question="第一轮纯文本查花费",
                assistant_answer="总花费 $100.00",
                produced_obj_ids=("obj_1",),
                created_at=base_ts,
            ),
        )
        await store.save(st1)

        st1_loaded = await store.load("sess_hist_a1")
        assert st1_loaded is not None
        assert st1_loaded.data_objects[0].columns[0].value_type == "numeric"
        assert st1_loaded.data_objects[0].columns[0].semantic_role == "measure"

        blk_t2 = {
            "block_id": "blk_1",
            "kind": "chart",
            "title": "7月消耗趋势",
            "obj_id": "obj_1",
            "chart_spec": {"chart_type": "bar", "encodings": {"x": "d", "y": ["cost"]}},
        }
        frozen_t2 = {
            "obj_1": {
                "frozen_at": (base_ts + timedelta(minutes=1)).isoformat(),
                "columns": [serialize_column_display_meta(col_full)],
                "rows": [{"cost": 100.0}],
                "value_labels": {},
                "row_count": 1,
                "is_truncated": False,
                "lane": "green",
                "sql": "SELECT 1",
            }
        }
        st1_loaded.pending_turn = SessionTurnRecord(
            turn_index=2,
            user_question="画消耗图",
            assistant_answer="已生成消耗图",
            report_blocks=(blk_t2,),
            frozen_objects=frozen_t2,
            created_at=base_ts + timedelta(minutes=1),
        )
        await store.save(st1_loaded)

        st1_loaded2 = await store.load("sess_hist_a1")
        assert st1_loaded2 is not None
        blk_t3 = {
            "block_id": "blk_2",
            "kind": "table",
            "title": "最新明细表",
            "obj_id": "obj_1",
        }
        frozen_t3 = {
            "obj_1": {
                "frozen_at": (base_ts + timedelta(minutes=2)).isoformat(),
                "columns": [serialize_column_display_meta(col_full)],
                "rows": [{"cost": 250.0}],
                "value_labels": {"slot": {"2": "Search Top"}},
                "row_count": 1,
                "is_truncated": False,
                "lane": "green",
                "sql": "SELECT 2",
            }
        }
        st1_loaded2.pending_turn = SessionTurnRecord(
            turn_index=3,
            user_question="再出明细表",
            assistant_answer="已生成明细表",
            report_blocks=(blk_t3,),
            frozen_objects=frozen_t3,
            created_at=base_ts + timedelta(minutes=2),
        )
        await store.save(st1_loaded2)

        # Alice session 2: pure text (no reports)
        st2 = SessionState(
            session_id="sess_hist_a2",
            actor="alice",
            domain_code="investment_analysis",
            status="completed",
            version=0,
            pending_turn=SessionTurnRecord(
                turn_index=1,
                user_question="你好纯聊天",
                assistant_answer="你好",
                created_at=base_ts + timedelta(minutes=3),
            ),
        )
        await store.save(st2)

        # Bob session: invisible to Alice
        st_bob = SessionState(
            session_id="sess_hist_bob",
            actor="bob",
            domain_code="investment_analysis",
            status="completed",
            version=0,
            pending_turn=SessionTurnRecord(
                turn_index=1,
                user_question="Bob 的报告",
                assistant_answer="Bob",
                report_blocks=(
                    {"block_id": "b1", "kind": "table", "title": "Bob表", "obj_id": "obj_1"},
                ),
                frozen_objects={},
                created_at=base_ts + timedelta(minutes=4),
            ),
        )
        await store.save(st_bob)

        # get_session_detail returns report_blocks & frozen_objects
        detail = await store.get_session_detail("sess_hist_a1", actor="alice")
        assert len(detail.turns) == 3
        assert detail.turns[0].report_blocks == ()
        assert detail.turns[1].report_blocks[0]["title"] == "7月消耗趋势"
        assert detail.turns[2].frozen_objects["obj_1"]["rows"] == [{"cost": 250.0}]

        # load_frozen_object returns latest turn's snapshot & enforces actor ownership
        snap = await store.load_frozen_object("sess_hist_a1", "obj_1", actor="alice")
        assert snap is not None
        assert snap["rows"] == [{"cost": 250.0}]
        assert snap["value_labels"] == {"slot": {"2": "Search Top"}}
        assert await store.load_frozen_object("sess_hist_a1", "obj_999", actor="alice") is None
        with pytest.raises(ForbiddenError):
            await store.load_frozen_object("sess_hist_a1", "obj_1", actor="bob")

        # list_sessions returns only Alice's sessions ordered by updated_at DESC
        sess_items, sess_total = await store.list_sessions(actor="alice", limit=10, offset=0)
        assert sess_total >= 2
        alice_map = {item["session_id"]: item for item in sess_items}
        assert "sess_hist_bob" not in alice_map
        assert alice_map["sess_hist_a1"]["turn_count"] == 3
        assert alice_map["sess_hist_a1"]["has_reports"] is True
        assert alice_map["sess_hist_a1"]["title"] == "第一轮纯文本查花费"
        assert alice_map["sess_hist_a2"]["has_reports"] is False

        # list_reports returns Alice's 2 report turns in DESC order (excludes Bob & Turn 1 text)
        rep_items, rep_total = await store.list_reports(actor="alice", limit=10, offset=0)
        a1_reports = [r for r in rep_items if r["session_id"] == "sess_hist_a1"]
        assert rep_total >= 2
        assert [r["turn_index"] for r in a1_reports] == [3, 2]
        assert [r["title"] for r in a1_reports] == ["最新明细表", "7月消耗趋势"]
        assert [r["block_kinds"] for r in a1_reports] == [["table"], ["chart"]]
        assert all(r["session_id"] != "sess_hist_bob" for r in rep_items)

        # delete_session enforces ownership & cascades cleanly
        with pytest.raises(ForbiddenError):
            await store.delete_session("sess_hist_a1", actor="bob")
        await store.delete_session("sess_hist_a1", actor="alice")
        assert await store.load("sess_hist_a1") is None
        with pytest.raises(NotFoundError):
            await store.delete_session("sess_hist_a1", actor="alice")
    finally:
        async with pg_engine.begin() as conn:
            await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id.in_(sids)))


async def test_alembic_rev_0008_upgrade_downgrade_and_pending_ask_judge_review_roundtrip(
    migrated_pg_url: str,
    pg_engine: AsyncEngine,
) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    repo_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrated_pg_url)

    async def _inspect_rev_0008() -> tuple[bool, bool]:
        async with pg_engine.connect() as conn:
            has_pa = bool(
                await conn.scalar(
                    text(
                        "SELECT EXISTS ("
                        "  SELECT 1 FROM information_schema.columns "
                        "  WHERE table_name = 'agent_sessions' AND column_name = 'pending_ask'"
                        ")"
                    )
                )
            )
            has_jr = bool(
                await conn.scalar(
                    text(
                        "SELECT EXISTS ("
                        "  SELECT 1 FROM information_schema.columns "
                        "  WHERE table_name = 'agent_turns' AND column_name = 'judge_review'"
                        ")"
                    )
                )
            )
            return has_pa, has_jr

    assert await _inspect_rev_0008() == (True, True)
    command.downgrade(cfg, "0007")
    try:
        assert await _inspect_rev_0008() == (False, False)
    finally:
        command.upgrade(cfg, "head")
    assert await _inspect_rev_0008() == (True, True)

    store = PgSessionStore(pg_engine)
    sid = "sess_rev0008_roundtrip"
    now = datetime(2026, 7, 2, 8, 0, tzinfo=UTC)
    async with pg_engine.begin() as conn:
        await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id == sid))

    try:
        pa = PendingAsk(
            tool_call_id="call_ask_9",
            turn_question="深度分析 6 月美区下滑",
            question="是否排除测试项目？",
            outline=("1. 趋势", "2. 渠道归因"),
            options=("确认开始", "排除项目 6"),
            created_at=now,
        )
        st = SessionState(
            session_id=sid,
            actor="alice",
            domain_code="investment_analysis",
            status="waiting_user",
            pending_ask=pa,
            version=0,
            messages=[ChatMessage(role="user", content="深度分析 6 月美区下滑")],
        )
        await store.save(st)

        loaded = await store.load(sid)
        assert loaded is not None
        assert loaded.status == "waiting_user"
        assert loaded.pending_ask is not None
        assert loaded.pending_ask.tool_call_id == "call_ask_9"

        sessions, _ = await store.list_sessions(actor="alice", limit=20, offset=0)
        matched = [s for s in sessions if s["session_id"] == sid]
        assert len(matched) == 1
        assert matched[0]["status"] == "waiting_user"
        assert matched[0]["title"] == "深度分析 6 月美区下滑"

        detail_paused = await store.get_session_detail(sid, actor="alice")
        assert detail_paused.pending_ask is not None
        assert detail_paused.pending_ask.tool_call_id == "call_ask_9"

        loaded.status = "completed"
        loaded.pending_ask = None
        loaded.pending_turn = SessionTurnRecord(
            turn_index=1,
            user_question="深度分析 6 月美区下滑",
            assistant_answer="分析报告正文",
            judge_review=JudgeReview(
                status="revise",
                model="judge-1",
                revised=True,
                revision_steps=2,
                summary="已补充过滤条件",
                issues=(),
            ),
            created_at=now + timedelta(minutes=2),
        )
        await store.save(loaded)

        detail_done = await store.get_session_detail(sid, actor="alice")
        assert detail_done.pending_ask is None
        assert detail_done.turns[0].judge_review is not None
        assert detail_done.turns[0].judge_review.revised is True

        # Save a fast turn with judge_review=None and verify true SQL NULL (not 'null'::jsonb)
        loaded2 = await store.load(sid)
        assert loaded2 is not None
        loaded2.pending_turn = SessionTurnRecord(
            turn_index=2,
            user_question="快速查数",
            assistant_answer="100",
            judge_review=None,
            created_at=now + timedelta(minutes=3),
        )
        await store.save(loaded2)
        async with pg_engine.connect() as conn:
            pending_is_sql_null = await conn.scalar(
                select(agent_sessions.c.pending_ask.is_(None)).where(
                    agent_sessions.c.session_id == sid
                )
            )
            turn2_judge_is_sql_null = await conn.scalar(
                select(agent_turns.c.judge_review.is_(None)).where(
                    agent_turns.c.session_id == sid,
                    agent_turns.c.turn_index == 2,
                )
            )
        assert pending_is_sql_null is True
        assert turn2_judge_is_sql_null is True
    finally:
        async with pg_engine.begin() as conn:
            await conn.execute(delete(agent_sessions).where(agent_sessions.c.session_id == sid))
