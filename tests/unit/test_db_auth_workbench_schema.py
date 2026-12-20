"""Offline L1 unit tests for Step 4 auth, RBAC/RLS, and workbench PG 17 schema."""

from __future__ import annotations

import io
from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Boolean, DateTime, Float, Integer, Table, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB

import datapilot.db as db_pkg
import datapilot.db.tables as db_tables
from datapilot.db import (
    METADATA,
    chat_sessions,
    chat_turns,
    role_table_grants,
    roles,
    user_rls_scopes,
    user_roles,
    user_sessions,
    users,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

FOUNDATION_TABLES = frozenset(
    {
        "datasources",
        "semantic_tables",
        "semantic_columns",
        "semantic_terms",
        "semantic_metrics",
        "semantic_rules",
        "semantic_events",
        "value_anchors",
        "semantic_fewshots",
        "semantic_embeddings",
        "data_objects",
        "user_preferences",
        "skills",
        "audit_traces",
        "sql_audit_logs",
    }
)

STEP4_TABLES = frozenset(
    {
        "users",
        "user_sessions",
        "roles",
        "role_table_grants",
        "user_roles",
        "user_rls_scopes",
        "chat_sessions",
        "chat_turns",
    }
)

STEP5_GOVERNANCE_TABLES = frozenset(
    {
        "departments",
        "department_members",
        "department_invitations",
        "department_table_grants",
        "llm_model_configs",
    }
)


def _index_columns(table: Table) -> dict[str, tuple[str, ...]]:
    return {str(idx.name): tuple(col.name for col in idx.columns) for idx in table.indexes}


def _unique_constraints(table: Table) -> dict[str, tuple[str, ...]]:
    return {
        str(constraint.name): tuple(col.name for col in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint) and constraint.name is not None
    }


def _foreign_keys(table: Table) -> dict[str, tuple[str, str | None]]:
    return {fk.parent.name: (fk.target_fullname, fk.ondelete) for fk in table.foreign_keys}


def test_metadata_contains_all_28_tables_and_exports_governance_tables() -> None:
    expected = FOUNDATION_TABLES | STEP4_TABLES | STEP5_GOVERNANCE_TABLES
    assert len(expected) == 28
    assert frozenset(METADATA.tables.keys()) == expected

    for name in STEP4_TABLES | STEP5_GOVERNANCE_TABLES:
        assert name in db_tables.__all__
        assert name in db_pkg.__all__
        assert getattr(db_tables, name) is METADATA.tables[name]
        assert getattr(db_pkg, name) is METADATA.tables[name]

    for table_name in STEP4_TABLES | STEP5_GOVERNANCE_TABLES:
        table = METADATA.tables[table_name]
        for col in table.columns:
            if isinstance(col.type, DateTime):
                assert col.type.timezone is True, f"{table_name}.{col.name} must be tz-aware"


def test_auth_and_rbac_table_columns_constraints_and_indexes() -> None:
    # users
    assert [c.name for c in users.primary_key.columns] == ["id"]
    assert users.c.email.unique is True
    assert users.c.email.nullable is False
    assert users.c.display_name.nullable is False
    assert users.c.password_hash.nullable is False
    assert isinstance(users.c.is_admin.type, Boolean)
    assert users.c.approved_by.nullable is True
    assert users.c.approved_at.nullable is True
    assert {
        "id",
        "email",
        "display_name",
        "password_hash",
        "dept_id",
        "requested_dept",
        "apply_reason",
        "is_admin",
        "status",
        "approved_by",
        "approved_at",
        "created_at",
        "updated_at",
    } == set(users.columns.keys())
    assert _index_columns(users) == {
        "ix_users_status": ("status",),
        "ix_users_dept_id": ("dept_id",),
    }

    # user_sessions
    assert [c.name for c in user_sessions.primary_key.columns] == ["token_hash"]
    assert _foreign_keys(user_sessions) == {"user_id": ("users.id", "CASCADE")}
    assert user_sessions.c.expires_at.nullable is False
    assert user_sessions.c.revoked_at.nullable is True
    assert user_sessions.c.last_seen_at.nullable is False
    assert _index_columns(user_sessions) == {
        "ix_user_sessions_user_id": ("user_id",),
        "ix_user_sessions_expires_at": ("expires_at",),
    }

    # roles
    assert [c.name for c in roles.primary_key.columns] == ["id"]
    assert roles.c.role_key.unique is True
    assert roles.c.role_key.nullable is False
    assert isinstance(roles.c.is_system.type, Boolean)
    assert {
        "id",
        "role_key",
        "display_name",
        "description",
        "dept_id",
        "is_system",
        "created_at",
        "updated_at",
    } == set(roles.columns.keys())

    # role_table_grants
    assert [c.name for c in role_table_grants.primary_key.columns] == ["id"]
    assert _foreign_keys(role_table_grants) == {"role_id": ("roles.id", "CASCADE")}
    for json_col in (
        "allowed_columns",
        "pii_columns",
        "required_rls_columns",
        "fixed_row_filters",
    ):
        assert isinstance(role_table_grants.c[json_col].type, JSONB)
        assert role_table_grants.c[json_col].nullable is False
    assert isinstance(role_table_grants.c.allow_all_rows.type, Boolean)
    assert _unique_constraints(role_table_grants) == {
        "uq_role_table_grants_role_table": ("role_id", "table_fqn")
    }
    assert _index_columns(role_table_grants) == {
        "ix_role_table_grants_role_id": ("role_id",),
    }

    # user_roles (composite primary key)
    assert [c.name for c in user_roles.primary_key.columns] == ["user_id", "role_id"]
    assert all(isinstance(c.type, Text) for c in user_roles.primary_key.columns)
    assert _foreign_keys(user_roles) == {
        "user_id": ("users.id", "CASCADE"),
        "role_id": ("roles.id", "CASCADE"),
    }
    assert isinstance(user_roles.c.assigned_at.type, DateTime)
    assert user_roles.c.assigned_at.nullable is False
    assert _index_columns(user_roles) == {"ix_user_roles_role_id": ("role_id",)}

    # user_rls_scopes
    assert [c.name for c in user_rls_scopes.primary_key.columns] == ["id"]
    assert _foreign_keys(user_rls_scopes) == {"user_id": ("users.id", "CASCADE")}
    assert isinstance(user_rls_scopes.c.values_json.type, JSONB)
    assert isinstance(user_rls_scopes.c.allow_all_rows.type, Boolean)
    assert _unique_constraints(user_rls_scopes) == {
        "uq_user_rls_scopes_user_table_col": ("user_id", "table_fqn", "column_name")
    }
    assert _index_columns(user_rls_scopes) == {"ix_user_rls_scopes_user_id": ("user_id",)}


def test_workbench_session_and_turn_tables_match_spec() -> None:
    # chat_sessions
    assert [c.name for c in chat_sessions.primary_key.columns] == ["session_id"]
    assert _foreign_keys(chat_sessions) == {"user_id": ("users.id", "CASCADE")}
    assert isinstance(chat_sessions.c.pending_interrupt_json.type, JSONB)
    assert chat_sessions.c.pending_interrupt_json.nullable is True
    assert {
        "session_id",
        "user_id",
        "dept_id",
        "title",
        "last_mode",
        "status",
        "pending_interrupt_json",
        "created_at",
        "updated_at",
    } == set(chat_sessions.columns.keys())
    assert _index_columns(chat_sessions) == {
        "ix_chat_sessions_user_updated": ("user_id", "updated_at"),
    }

    # chat_turns
    assert [c.name for c in chat_turns.primary_key.columns] == ["id"]
    assert _foreign_keys(chat_turns) == {"session_id": ("chat_sessions.session_id", "CASCADE")}
    assert isinstance(chat_turns.c.turn_index.type, Integer)
    assert isinstance(chat_turns.c.is_report.type, Boolean)
    assert isinstance(chat_turns.c.latency_ms.type, Float)
    assert chat_turns.c.risk_banner.nullable is True
    for json_col in (
        "sql_events_json",
        "chart_blocks_json",
        "chart_snapshots_json",
        "provenance_json",
        "proposed_preferences_json",
        "active_obj_ids_json",
        "token_usage_json",
    ):
        assert isinstance(chat_turns.c[json_col].type, JSONB)
        assert chat_turns.c[json_col].nullable is False
    assert {
        "id",
        "session_id",
        "user_id",
        "turn_index",
        "trace_id",
        "question",
        "requested_mode",
        "resolved_mode",
        "status",
        "summary_text",
        "report_markdown",
        "is_report",
        "report_title",
        "judge_status",
        "risk_banner",
        "sql_events_json",
        "chart_blocks_json",
        "chart_snapshots_json",
        "provenance_json",
        "proposed_preferences_json",
        "active_obj_ids_json",
        "token_usage_json",
        "latency_ms",
        "created_at",
    } == set(chat_turns.columns.keys())
    assert _index_columns(chat_turns) == {
        "ix_chat_turns_session_turn": ("session_id", "turn_index"),
        "ix_chat_turns_user_reports": ("user_id", "is_report", "created_at"),
    }


def test_alembic_migration_chain_and_offline_ddl_round_trip() -> None:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(REPO_ROOT / "src/datapilot/db/migrations"))
    script = ScriptDirectory.from_config(cfg)

    heads = script.get_heads()
    assert heads == ["0003_governance_and_llm_config"]

    rev_0003 = script.get_revision("0003_governance_and_llm_config")
    assert rev_0003 is not None
    assert rev_0003.down_revision == "0002_auth_rbac_and_workbench"

    rev_0002 = script.get_revision("0002_auth_rbac_and_workbench")
    assert rev_0002 is not None
    assert rev_0002.down_revision == "0001_initial_foundation"

    rev_0001 = script.get_revision("0001_initial_foundation")
    assert rev_0001 is not None
    assert rev_0001.down_revision is None

    module = rev_0002.module

    upgrade_buf = io.StringIO()
    upgrade_ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": upgrade_buf},
    )
    with Operations.context(upgrade_ctx):
        module.upgrade()
    upgrade_sql = upgrade_buf.getvalue()

    for table_name in (
        "users",
        "user_sessions",
        "roles",
        "role_table_grants",
        "user_roles",
        "user_rls_scopes",
        "chat_sessions",
        "chat_turns",
    ):
        assert f"CREATE TABLE {table_name}" in upgrade_sql

    for idx_name in (
        "ix_users_status",
        "ix_users_dept_id",
        "ix_user_sessions_user_id",
        "ix_user_sessions_expires_at",
        "ix_role_table_grants_role_id",
        "ix_user_roles_role_id",
        "ix_user_rls_scopes_user_id",
        "ix_chat_sessions_user_updated",
        "ix_chat_turns_session_turn",
        "ix_chat_turns_user_reports",
    ):
        assert f"CREATE INDEX {idx_name}" in upgrade_sql

    assert "uq_role_table_grants_role_table" in upgrade_sql
    assert "uq_user_rls_scopes_user_table_col" in upgrade_sql

    downgrade_buf = io.StringIO()
    downgrade_ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": downgrade_buf},
    )
    with Operations.context(downgrade_ctx):
        module.downgrade()
    downgrade_sql = downgrade_buf.getvalue()

    expected_drop_order = [
        "DROP TABLE chat_turns",
        "DROP TABLE chat_sessions",
        "DROP TABLE user_rls_scopes",
        "DROP TABLE user_roles",
        "DROP TABLE role_table_grants",
        "DROP TABLE roles",
        "DROP TABLE user_sessions",
        "DROP TABLE users",
    ]
    positions = [downgrade_sql.index(stmt) for stmt in expected_drop_order]
    assert positions == sorted(positions)
