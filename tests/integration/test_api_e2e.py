"""Live E2E integration tests for DataPilot FastAPI workbench across PG 17, MySQL, and Doris."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.agent import AgentOrchestrator, ToolRuntimeDeps
from datapilot.api import (
    ApiSettings,
    LocalPasswordAuthProvider,
    RlsScopeInput,
    RoleTableGrantRecord,
    WorkbenchRuntime,
    WorkbenchStore,
    create_app,
    hash_password,
)
from datapilot.core.security import CredentialCipher
from datapilot.data import DataExecutor, DorisAdapter, MySQLAdapter, ParquetStore
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceCreate,
    DatasourceRepository,
    PostgresCheckpointerManager,
    audit_traces,
    chat_sessions,
    chat_turns,
    data_objects,
    datasources,
    role_table_grants,
    roles,
    semantic_columns,
    semantic_events,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    sql_audit_logs,
    user_preferences,
    user_rls_scopes,
    user_roles,
    user_sessions,
    users,
    value_anchors,
)
from datapilot.llm import ChatCompletionResult, LlmMessage, ModelRole, ToolCallRequest
from datapilot.memory import LineageManager, PreferenceManager
from datapilot.observability import AuditStore
from datapilot.semantic import SemanticDrafter, SemanticRetriever, SemanticStore, SkillRegistry

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WAREHOUSE_ENV_PATH = _REPO_ROOT / "deploy" / "test-warehouse" / ".env"
_SKILLS_ROOT = _REPO_ROOT / "skills"
_CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
_CSRF_HEADERS: dict[str, str] = {"X-Requested-With": "DataPilot"}
_E2E_USER_CRED = "LiveE2E_Credential_2026!"

type ScriptedResponder = (
    ChatCompletionResult | Exception | Callable[[list[dict[str, Any]]], ChatCompletionResult]
)


class _ScriptedLlmRouter:
    """Deterministic zero-cost LLM router for live PG 17 + Doris + MySQL API E2E tests."""

    def __init__(self) -> None:
        self._by_role: dict[ModelRole, list[ScriptedResponder]] = {}

    def push(self, role: ModelRole, *items: ScriptedResponder) -> None:
        self._by_role.setdefault(role, []).extend(items)

    async def chat(
        self,
        role: ModelRole,
        messages: Sequence[LlmMessage | Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ChatCompletionResult:
        del tools, response_format, temperature, max_tokens
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        queue = self._by_role.get(role)
        if not queue:
            raise AssertionError(f"Unexpected LLM call for role={role.value}")
        nxt = queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if callable(nxt):
            return nxt(normalized)
        return nxt


@dataclass(slots=True)
class _ApiCleanupScope:
    engine: AsyncEngine
    ds_doris_id: str
    ds_mysql_id: str
    ds_doris_name: str
    ds_mysql_name: str
    term_name: str
    metric_spend: str
    rule_key: str
    event_key: str
    role_ids: list[str]
    user_ids: list[str]
    dept_ids: list[str]
    session_ids: list[str]
    obj_ids: list[str]
    drafted_table_ids: list[str]


def _load_warehouse_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if _WAREHOUSE_ENV_PATH.is_file():
        for raw_line in _WAREHOUSE_ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    for key, val in os.environ.items():
        if key.startswith(("TEST_MYSQL_", "TEST_DORIS_")):
            values[key] = val
    return values


def _llm_text(role: ModelRole, content: str) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=role,
        model=f"fake-{role.value}",
        content=content,
        prompt_tokens=90,
        completion_tokens=36,
        total_tokens=126,
        latency_ms=6.0,
        finish_reason="stop",
    )


def _llm_tools(*calls: tuple[str, str, dict[str, Any]]) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake-reasoning",
        content="",
        tool_calls=tuple(
            ToolCallRequest(
                id=call_id,
                name=tool_name,
                arguments_json=json.dumps(args, ensure_ascii=False),
            )
            for call_id, tool_name, args in calls
        ),
        prompt_tokens=96,
        completion_tokens=28,
        total_tokens=124,
        latency_ms=8.0,
        finish_reason="tool_calls",
    )


def _parse_sse(body_text: str) -> list[tuple[str, dict[str, Any]]]:
    normalized = body_text.replace("\r\n", "\n").replace("\r", "\n")
    events: list[tuple[str, dict[str, Any]]] = []
    for raw_frame in normalized.split("\n\n"):
        frame = raw_frame.strip()
        if not frame:
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


def _extract_preview_rows(
    messages: Sequence[Mapping[str, Any]],
    *,
    obj_id: str,
) -> list[dict[str, str]]:
    for msg in reversed(messages):
        if msg.get("role") != "tool":
            continue
        try:
            payload = json.loads(str(msg.get("content") or ""))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, Mapping) or payload.get("obj_id") != obj_id:
            continue
        preview = str(payload.get("preview") or "")
        lines = [line.strip() for line in preview.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        headers = [col.strip() for col in lines[1].split("|")]
        rows: list[dict[str, str]] = []
        for data_line in lines[2:]:
            if data_line.startswith("..."):
                break
            cells = [cell.strip() for cell in data_line.split("|")]
            if len(cells) == len(headers):
                rows.append(dict(zip(headers, cells, strict=True)))
        return rows
    raise AssertionError(f"Could not extract preview rows for obj_id={obj_id!r}")


async def _cleanup_all_rows(scope: _ApiCleanupScope) -> None:
    async with scope.engine.begin() as conn:
        if scope.session_ids or scope.user_ids:
            sql_cond = (
                sql_audit_logs.c.session_id.in_(scope.session_ids)
                | sql_audit_logs.c.user_id.in_(scope.user_ids)
                if scope.session_ids and scope.user_ids
                else (
                    sql_audit_logs.c.session_id.in_(scope.session_ids)
                    if scope.session_ids
                    else sql_audit_logs.c.user_id.in_(scope.user_ids)
                )
            )
            await conn.execute(delete(sql_audit_logs).where(sql_cond))

            trace_cond = (
                audit_traces.c.session_id.in_(scope.session_ids)
                | audit_traces.c.user_id.in_(scope.user_ids)
                if scope.session_ids and scope.user_ids
                else (
                    audit_traces.c.session_id.in_(scope.session_ids)
                    if scope.session_ids
                    else audit_traces.c.user_id.in_(scope.user_ids)
                )
            )
            await conn.execute(delete(audit_traces).where(trace_cond))

        if scope.session_ids or scope.obj_ids or scope.user_ids:
            clauses: list[Any] = []
            if scope.session_ids:
                clauses.append(data_objects.c.session_id.in_(scope.session_ids))
            if scope.obj_ids:
                clauses.append(data_objects.c.obj_id.in_(scope.obj_ids))
            if scope.user_ids:
                clauses.append(data_objects.c.user_id.in_(scope.user_ids))
            cond = clauses[0]
            for extra in clauses[1:]:
                cond = cond | extra
            await conn.execute(delete(data_objects).where(cond))

        owners = [*scope.user_ids, *scope.dept_ids]
        if owners:
            await conn.execute(
                delete(user_preferences).where(user_preferences.c.owner_id.in_(owners))
            )

        if scope.session_ids:
            await conn.execute(
                delete(chat_turns).where(chat_turns.c.session_id.in_(scope.session_ids))
            )
            await conn.execute(
                delete(chat_sessions).where(chat_sessions.c.session_id.in_(scope.session_ids))
            )
        if scope.user_ids:
            await conn.execute(delete(chat_turns).where(chat_turns.c.user_id.in_(scope.user_ids)))
            await conn.execute(
                delete(chat_sessions).where(chat_sessions.c.user_id.in_(scope.user_ids))
            )
            await conn.execute(
                delete(user_sessions).where(user_sessions.c.user_id.in_(scope.user_ids))
            )
            await conn.execute(
                delete(user_rls_scopes).where(user_rls_scopes.c.user_id.in_(scope.user_ids))
            )
            await conn.execute(delete(user_roles).where(user_roles.c.user_id.in_(scope.user_ids)))
            await conn.execute(delete(users).where(users.c.id.in_(scope.user_ids)))

        if scope.role_ids:
            await conn.execute(
                delete(role_table_grants).where(role_table_grants.c.role_id.in_(scope.role_ids))
            )
            await conn.execute(delete(roles).where(roles.c.id.in_(scope.role_ids)))

        await conn.execute(
            delete(semantic_events).where(semantic_events.c.event_key == scope.event_key)
        )
        await conn.execute(
            delete(semantic_rules).where(semantic_rules.c.rule_key == scope.rule_key)
        )
        await conn.execute(
            delete(semantic_metrics).where(semantic_metrics.c.name == scope.metric_spend)
        )
        await conn.execute(delete(semantic_terms).where(semantic_terms.c.name == scope.term_name))

        ds_ids = (scope.ds_doris_id, scope.ds_mysql_id)
        tbl_subq = select(semantic_tables.c.id).where(semantic_tables.c.datasource_id.in_(ds_ids))
        await conn.execute(delete(value_anchors).where(value_anchors.c.table_id.in_(tbl_subq)))
        await conn.execute(
            delete(semantic_columns).where(semantic_columns.c.table_id.in_(tbl_subq))
        )
        if scope.drafted_table_ids:
            await conn.execute(
                delete(value_anchors).where(value_anchors.c.table_id.in_(scope.drafted_table_ids))
            )
            await conn.execute(
                delete(semantic_columns).where(
                    semantic_columns.c.table_id.in_(scope.drafted_table_ids)
                )
            )
        await conn.execute(
            delete(semantic_tables).where(semantic_tables.c.datasource_id.in_(ds_ids))
        )
        await conn.execute(
            delete(datasources).where(
                datasources.c.id.in_(ds_ids)
                | datasources.c.name.in_((scope.ds_doris_name, scope.ds_mysql_name))
            )
        )

        if scope.session_ids:
            for ckpt_table in _CHECKPOINT_TABLES:
                exists = (
                    await conn.execute(
                        text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{ckpt_table}"}
                    )
                ).scalar_one_or_none()
                if exists is not None:
                    await conn.execute(
                        text(f"DELETE FROM {ckpt_table} WHERE thread_id = ANY(:tids)"),
                        {"tids": list(scope.session_ids)},
                    )


async def _count_residual(scope: _ApiCleanupScope) -> dict[str, int]:
    counts: dict[str, int] = {}
    ds_ids = (scope.ds_doris_id, scope.ds_mysql_id)
    owners = [*scope.user_ids, *scope.dept_ids]

    async with scope.engine.connect() as conn:
        for name, stmt in (
            (
                "datasources",
                select(func.count()).select_from(datasources).where(datasources.c.id.in_(ds_ids)),
            ),
            (
                "semantic_tables",
                select(func.count())
                .select_from(semantic_tables)
                .where(semantic_tables.c.datasource_id.in_(ds_ids)),
            ),
            (
                "semantic_terms",
                select(func.count())
                .select_from(semantic_terms)
                .where(semantic_terms.c.name == scope.term_name),
            ),
            (
                "semantic_metrics",
                select(func.count())
                .select_from(semantic_metrics)
                .where(semantic_metrics.c.name == scope.metric_spend),
            ),
            (
                "semantic_rules",
                select(func.count())
                .select_from(semantic_rules)
                .where(semantic_rules.c.rule_key == scope.rule_key),
            ),
            (
                "semantic_events",
                select(func.count())
                .select_from(semantic_events)
                .where(semantic_events.c.event_key == scope.event_key),
            ),
            (
                "users",
                select(func.count()).select_from(users).where(users.c.id.in_(scope.user_ids)),
            ),
            (
                "user_sessions",
                select(func.count())
                .select_from(user_sessions)
                .where(user_sessions.c.user_id.in_(scope.user_ids)),
            ),
            (
                "roles",
                select(func.count()).select_from(roles).where(roles.c.id.in_(scope.role_ids)),
            ),
            (
                "role_table_grants",
                select(func.count())
                .select_from(role_table_grants)
                .where(role_table_grants.c.role_id.in_(scope.role_ids)),
            ),
            (
                "user_roles",
                select(func.count())
                .select_from(user_roles)
                .where(user_roles.c.user_id.in_(scope.user_ids)),
            ),
            (
                "user_rls_scopes",
                select(func.count())
                .select_from(user_rls_scopes)
                .where(user_rls_scopes.c.user_id.in_(scope.user_ids)),
            ),
            (
                "chat_sessions",
                select(func.count())
                .select_from(chat_sessions)
                .where(chat_sessions.c.user_id.in_(scope.user_ids)),
            ),
            (
                "chat_turns",
                select(func.count())
                .select_from(chat_turns)
                .where(chat_turns.c.user_id.in_(scope.user_ids)),
            ),
            (
                "data_objects",
                select(func.count())
                .select_from(data_objects)
                .where(data_objects.c.user_id.in_(scope.user_ids)),
            ),
            (
                "user_preferences",
                select(func.count())
                .select_from(user_preferences)
                .where(user_preferences.c.owner_id.in_(owners)),
            ),
            (
                "audit_traces",
                select(func.count())
                .select_from(audit_traces)
                .where(audit_traces.c.user_id.in_(scope.user_ids)),
            ),
            (
                "sql_audit_logs",
                select(func.count())
                .select_from(sql_audit_logs)
                .where(sql_audit_logs.c.user_id.in_(scope.user_ids)),
            ),
        ):
            counts[name] = int((await conn.execute(stmt)).scalar_one())

        for ckpt_table in _CHECKPOINT_TABLES:
            exists = (
                await conn.execute(
                    text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{ckpt_table}"}
                )
            ).scalar_one_or_none()
            if exists is not None and scope.session_ids:
                counts[ckpt_table] = int(
                    (
                        await conn.execute(
                            text(f"SELECT COUNT(*) FROM {ckpt_table} WHERE thread_id = ANY(:tids)"),
                            {"tids": list(scope.session_ids)},
                        )
                    ).scalar_one()
                )
            else:
                counts[ckpt_table] = 0
    return counts


@pytest.mark.integration
async def test_api_workbench_live_e2e_pg17_mysql_doris(tmp_path: Path) -> None:
    """Full live FastAPI E2E across PG 17 + Doris + MySQL with 0 residual PG rows on teardown."""
    env = _load_warehouse_env()
    mysql_password = env.get("TEST_MYSQL_PASSWORD")
    if not mysql_password:
        pytest.skip(
            "TEST_MYSQL_PASSWORD not configured in environment or deploy/test-warehouse/.env"
        )
    doris_password = env.get("TEST_DORIS_PASSWORD", "")

    suffix = uuid.uuid4().hex[:8]
    prefix = f"api_e2e_{suffix}"
    db_settings = DatabaseSettings()
    pool = DatabasePool(db_settings)
    assert await pool.ping() is True

    cipher = CredentialCipher([Fernet.generate_key()])
    ds_repo = DatasourceRepository(pool.engine, cipher)
    semantic_store = SemanticStore(pool.engine)
    retriever = SemanticRetriever(pool.engine, embedder=None)
    skill_registry = SkillRegistry(_SKILLS_ROOT, engine=pool.engine)
    lineage_mgr = LineageManager(pool.engine)
    pref_mgr = PreferenceManager(pool.engine)
    audit_store = AuditStore(pool.engine)
    parquet_dir = tmp_path / "parquet"
    parquet_store = ParquetStore(parquet_dir)
    wb_store = WorkbenchStore(
        pool.engine,
        parquet_store=parquet_store,
        lineage_manager=lineage_mgr,
    )

    ds_doris_id = f"{prefix}_ds_doris"
    ds_mysql_id = f"{prefix}_ds_mysql"
    ds_doris_name = f"{prefix}_live_doris"
    ds_mysql_name = f"{prefix}_live_mysql"
    term_name = f"{prefix}_cost_term"
    metric_spend = f"{prefix}_spend_micros"
    rule_key = f"{prefix}_rule"
    event_key = f"{prefix}_event"
    dept_growth = f"{prefix}_growth"
    dept_platform = f"{prefix}_platform"

    cleanup = _ApiCleanupScope(
        engine=pool.engine,
        ds_doris_id=ds_doris_id,
        ds_mysql_id=ds_mysql_id,
        ds_doris_name=ds_doris_name,
        ds_mysql_name=ds_mysql_name,
        term_name=term_name,
        metric_spend=metric_spend,
        rule_key=rule_key,
        event_key=event_key,
        role_ids=[],
        user_ids=[],
        dept_ids=[dept_growth, dept_platform],
        session_ids=[],
        obj_ids=[],
        drafted_table_ids=[],
    )
    test_succeeded = False
    try:
        # 1. Save encrypted datasources and connect live Doris + MySQL adapters.
        await ds_repo.save(
            DatasourceCreate(
                id=ds_doris_id,
                name=ds_doris_name,
                dialect="doris",
                host=env.get("TEST_DORIS_HOST", "127.0.0.1"),
                port=int(env.get("TEST_DORIS_PORT", "19030")),
                username=env.get("TEST_DORIS_USER", "root"),
                password=SecretStr(doris_password),
                database=env.get("TEST_DORIS_DB", "tianji_bi"),
                query_timeout_sec=20,
            )
        )
        await ds_repo.save(
            DatasourceCreate(
                id=ds_mysql_id,
                name=ds_mysql_name,
                dialect="mysql",
                host=env.get("TEST_MYSQL_HOST", "127.0.0.1"),
                port=int(env.get("TEST_MYSQL_PORT", "13306")),
                username=env.get("TEST_MYSQL_USER", "root"),
                password=SecretStr(mysql_password),
                database=env.get("TEST_MYSQL_DB", "tianji_bi"),
                query_timeout_sec=15,
            )
        )
        doris_adapter = DorisAdapter(await ds_repo.get_connection_config(ds_doris_id), cipher)
        mysql_adapter = MySQLAdapter(await ds_repo.get_connection_config(ds_mysql_id), cipher)
        assert await doris_adapter.ping() is True
        assert await mysql_adapter.ping() is True

        # 2. Live DDL drafting into PG 17 + partition key + synthetic metric/rule/event.
        doris_draft = await SemanticDrafter(doris_adapter, datasource_id=ds_doris_id).draft_tables()
        mysql_draft = await SemanticDrafter(mysql_adapter, datasource_id=ds_mysql_id).draft_tables()
        await semantic_store.upsert_draft_result(doris_draft)
        await semantic_store.upsert_draft_result(mysql_draft)
        async with pool.engine.connect() as conn:
            t_rows = (
                await conn.execute(
                    select(semantic_tables.c.id).where(
                        semantic_tables.c.datasource_id.in_((ds_doris_id, ds_mysql_id))
                    )
                )
            ).all()
        cleanup.drafted_table_ids.extend(str(r[0]) for r in t_rows)

        async with pool.engine.begin() as conn:
            await conn.execute(
                update(semantic_tables)
                .where(
                    (semantic_tables.c.datasource_id == ds_doris_id)
                    & (semantic_tables.c.table_fqn == "ads_google_ads_realtime_daily")
                )
                .values(
                    partition_column="stat_date",
                    partition_format="date",
                    max_partition_span_days=90,
                )
            )
            rt_tid = (
                await conn.execute(
                    select(semantic_tables.c.id).where(
                        (semantic_tables.c.datasource_id == ds_doris_id)
                        & (semantic_tables.c.table_fqn == "ads_google_ads_realtime_daily")
                    )
                )
            ).scalar_one()
            await conn.execute(
                update(semantic_columns)
                .where(
                    (semantic_columns.c.table_id == rt_tid)
                    & (semantic_columns.c.column_name == "stat_date")
                )
                .values(is_partition_key=True)
            )

        synthetic_yaml = f"""
semantic_version: v1
terms:
  - name: {term_name}
    display_name: API E2E Cost Micros
    description: Live API E2E glossary entry.
    synonyms: [api_cost_micros]
    related_tables: [ads_google_ads_realtime_daily]
    related_columns: [cost_micros]
    status: certified
metrics:
  - name: {metric_spend}
    display_name: API E2E Ad Spend Micros
    description: Additive sum of raw micros cost.
    synonyms: [api_e2e_spend, cost_micros]
    expression: cost_micros
    additivity: additive
    unit: micros
    routes:
      - table_fqn: ads_google_ads_realtime_daily
        priority: 1
        expression: cost_micros
        grain: [stat_date, project_id, ad_network_type]
    status: draft
rules:
  - rule_key: {rule_key}
    name: Micros 归因规则
    description: Attribution lag reminder.
    rule_type: calculation
    rule_body: 近期投放数据存在归因延迟，汇报时须提示。
    applies_to_tables: [ads_google_ads_realtime_daily]
    applies_to_metrics: [{metric_spend}]
    severity: warning
    status: active
events:
  - event_key: {event_key}
    title: API E2E 渠道出价调整
    description: 2026-12-10 调整投放渠道出价。
    event_type: campaign_change
    start_time: 2026-12-08T00:00:00Z
    end_time: 2026-12-17T23:59:59Z
    affected_tables: [ads_google_ads_realtime_daily]
    affected_metrics: [{metric_spend}]
    status: active
"""
        await semantic_store.import_yaml(synthetic_yaml)
        assert await semantic_store.certify_metric(metric_spend) is True

        exported_mysql = await semantic_store.export_bundle(datasource_id=ds_mysql_id)
        mysql_projects = next(t for t in exported_mysql.tables if t.table_fqn == "projects")
        drafted_project_pii = tuple(
            sorted(col.column_name for col in mysql_projects.columns if col.is_pii)
        )
        assert "ads_secret_file_name" in drafted_project_pii

        # 3. Create isolated RBAC roles and bootstrap admin + User B in PG 17.
        admin_role = await wb_store.upsert_role(
            role_key=f"{prefix}_admin_role",
            display_name="E2E Admin Role",
            table_grants=[
                RoleTableGrantRecord(
                    table_fqn="ads_google_ads_realtime_daily",
                    allowed_columns=(
                        "stat_date",
                        "project_id",
                        "ad_network_type",
                        "ad_group_name",
                        "cost_micros",
                        "clicks",
                        "impressions",
                    ),
                    allow_all_rows=True,
                ),
                RoleTableGrantRecord(
                    table_fqn="projects",
                    allowed_columns=("id", "property_name", "platform"),
                    pii_columns=drafted_project_pii,
                    allow_all_rows=True,
                ),
            ],
        )
        growth_role = await wb_store.upsert_role(
            role_key=f"{prefix}_growth_role",
            display_name="E2E Growth Role",
            table_grants=[
                RoleTableGrantRecord(
                    table_fqn="ads_google_ads_realtime_daily",
                    allowed_columns=(
                        "stat_date",
                        "project_id",
                        "ad_network_type",
                        "ad_group_name",
                        "cost_micros",
                        "clicks",
                        "impressions",
                    ),
                    required_rls_columns=("project_id",),
                    allow_all_rows=False,
                ),
                RoleTableGrantRecord(
                    table_fqn="projects",
                    allowed_columns=("id", "property_name", "platform"),
                    pii_columns=drafted_project_pii,
                    allow_all_rows=True,
                ),
            ],
        )
        cleanup.role_ids.extend((admin_role.role.id, growth_role.role.id))

        admin_email = f"{prefix}_admin@datapilot.local"
        admin_user = await wb_store.create_user(
            email=admin_email,
            display_name="E2E Admin",
            password_hash=hash_password(_E2E_USER_CRED),
            dept_id=dept_platform,
            is_admin=True,
            status="active",
            approved_by="e2e",
            approved_at=datetime.now(UTC),
        )
        await wb_store.set_user_roles(admin_user.id, [admin_role.role.id])
        await wb_store.set_user_rls_scopes(
            admin_user.id,
            [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)],
        )
        cleanup.user_ids.append(admin_user.id)

        user_b_email = f"{prefix}_other@datapilot.local"
        user_b = await wb_store.create_user(
            email=user_b_email,
            display_name="E2E Other Analyst",
            password_hash=hash_password(_E2E_USER_CRED),
            dept_id=dept_growth,
            is_admin=False,
            status="active",
            approved_by=admin_user.id,
            approved_at=datetime.now(UTC),
        )
        await wb_store.set_user_roles(user_b.id, [growth_role.role.id])
        await wb_store.set_user_rls_scopes(
            user_b.id,
            [RlsScopeInput(table_fqn="*", column_name="project_id", op="eq", values=(99,))],
        )
        cleanup.user_ids.append(user_b.id)

        # 4. Wire real AgentOrchestrator + AsyncPostgresSaver + FastAPI app.
        llm = _ScriptedLlmRouter()
        async with PostgresCheckpointerManager(db_settings) as ckpt_mgr:
            deps = ToolRuntimeDeps(
                llm_router=llm,
                retriever=retriever,
                data_executor=DataExecutor(parquet_store),
                adapters={
                    ds_doris_id: doris_adapter,
                    ds_mysql_id: mysql_adapter,
                },
                semantic_store=semantic_store,
                skill_registry=skill_registry,
                lineage_manager=lineage_mgr,
                preference_manager=pref_mgr,
                audit_store=audit_store,
                default_datasource_id=ds_doris_id,
            )
            orch = AgentOrchestrator(deps, checkpointer=ckpt_mgr.saver)
            api_settings = ApiSettings(
                app_env="test",
                allowed_origins=("http://localhost:3000", "http://testserver"),
            )
            runtime = WorkbenchRuntime(
                settings=api_settings,
                store=wb_store,
                auth_provider=LocalPasswordAuthProvider(wb_store),
                orchestrator=orch,
                preference_manager=pref_mgr,
                lineage_manager=lineage_mgr,
                audit_store=audit_store,
                semantic_store=semantic_store,
                parquet_store=parquet_store,
            )
            app = create_app(runtime=runtime, settings=api_settings)

            async with (
                httpx.AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as admin_client,
                httpx.AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as user_a_client,
                httpx.AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://testserver"
                ) as user_b_client,
            ):
                # --- A. Register (Immediate Active + Zero Grants) -> Admin Assign Roles/RLS ---
                user_a_email = f"{prefix}_analyst@datapilot.local"
                reg = await user_a_client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": user_a_email,
                        "display_name": "E2E Growth Analyst",
                        "password": _E2E_USER_CRED,
                    },
                    headers=_CSRF_HEADERS,
                )
                assert reg.status_code == 201
                assert reg.json()["status"] == "active"
                assert reg.json()["table_grants_summary"] == []
                user_a_id = reg.json()["id"]
                cleanup.user_ids.append(user_a_id)

                login_a = await user_a_client.post(
                    "/api/v1/auth/login",
                    json={"email": user_a_email, "password": _E2E_USER_CRED},
                    headers=_CSRF_HEADERS,
                )
                assert login_a.status_code == 200
                raw_cookie_a = user_a_client.cookies.get("dp_session")
                assert raw_cookie_a is not None
                assert raw_cookie_a not in login_a.text

                # Active account with zero table grants can open empty workbench but has no tables.
                sessions_before = await user_a_client.get("/api/v1/sessions")
                assert sessions_before.status_code == 200
                assert sessions_before.json()["items"] == []
                me_before = (await user_a_client.get("/api/v1/auth/me")).json()
                assert me_before["table_grants_summary"] == []

                assert (
                    await admin_client.post(
                        "/api/v1/auth/login",
                        json={"email": admin_email, "password": _E2E_USER_CRED},
                        headers=_CSRF_HEADERS,
                    )
                ).status_code == 200

                approve = await admin_client.post(
                    f"/api/v1/admin/users/{user_a_id}/approve",
                    json={
                        "dept_id": dept_growth,
                        "role_ids": [growth_role.role.id],
                        "rls_scopes": [
                            {
                                "table_fqn": "ads_google_ads_realtime_daily",
                                "column_name": "project_id",
                                "op": "eq",
                                "values": [5],
                            }
                        ],
                    },
                    headers=_CSRF_HEADERS,
                )
                assert approve.status_code == 200
                assert approve.json()["status"] == "active"

                # Instant active context without re-login!
                me_a = (await user_a_client.get("/api/v1/auth/me")).json()
                assert me_a["status"] == "active"
                assert len(me_a["table_grants_summary"]) == 2

                # --- B. Fast SSE hitting Doris + Yellow-card retry + RLS + Snapshot fallback ---
                fast_obj_id = f"{prefix}_fast_daily"
                cleanup.obj_ids.append(fast_obj_id)

                def _fast_grounded_answer(
                    messages: list[dict[str, Any]],
                ) -> ChatCompletionResult:
                    rows = _extract_preview_rows(messages, obj_id=fast_obj_id)
                    assert len(rows) == 3
                    first, last = rows[0], rows[-1]
                    return _llm_text(
                        ModelRole.REASONING,
                        (
                            f"已基于 Doris 实时投放表完成趋势统计：{first['stat_date']} 的 "
                            f"total_cost_micros 为 {first['total_cost_micros']}、total_clicks 为 "
                            f"{first['total_clicks']}；{last['stat_date']} 的 "
                            f"total_cost_micros 为 {last['total_cost_micros']}、total_clicks 为 "
                            f"{last['total_clicks']}。"
                        ),
                    )

                llm.push(
                    ModelRole.REASONING,
                    _llm_tools(
                        (
                            "fast_rc",
                            "retrieve_context",
                            {
                                "query": f"AG_Broad_01 {metric_spend} cost_micros",
                                "datasource_id": ds_doris_id,
                            },
                        )
                    ),
                    # Missing partition predicate -> real Gate 3 yellow card
                    _llm_tools(
                        (
                            "fast_sql_bad",
                            "run_warehouse_sql",
                            {
                                "sql": (
                                    "SELECT stat_date, SUM(cost_micros) AS total_cost_micros, "
                                    "SUM(clicks) AS total_clicks "
                                    "FROM ads_google_ads_realtime_daily "
                                    "GROUP BY stat_date ORDER BY stat_date"
                                ),
                                "datasource_id": ds_doris_id,
                                "obj_id": fast_obj_id,
                            },
                        )
                    ),
                    # Valid Doris SQL -> real Gate 2 injects project_id = 5 RLS
                    _llm_tools(
                        (
                            "fast_sql_ok",
                            "run_warehouse_sql",
                            {
                                "sql": (
                                    "SELECT stat_date, SUM(cost_micros) AS total_cost_micros, "
                                    "SUM(clicks) AS total_clicks "
                                    "FROM ads_google_ads_realtime_daily "
                                    "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-10' "
                                    "GROUP BY stat_date ORDER BY stat_date"
                                ),
                                "datasource_id": ds_doris_id,
                                "obj_id": fast_obj_id,
                            },
                        )
                    ),
                    _llm_tools(
                        (
                            "fast_chart",
                            "render_report_block",
                            {
                                "obj_id": fast_obj_id,
                                "chart_type": "line",
                                "title": "项目 5 近 3 天投放趋势",
                                "encodings": {"x": "stat_date", "y": ["total_cost_micros"]},
                            },
                        ),
                        (
                            "fast_pref",
                            "propose_memory",
                            {
                                "preference_key": "display.currency",
                                "preference_value": "USD",
                                "description": "默认按美元展示花费",
                            },
                        ),
                    ),
                    _fast_grounded_answer,
                )

                fast_sse = await user_a_client.post(
                    "/api/v1/chat/stream",
                    json={
                        "question": f"查询 AG_Broad_01 {metric_spend} cost_micros",
                        "mode": "fast",
                    },
                    headers=_CSRF_HEADERS,
                )
                assert fast_sse.status_code == 200
                fast_events = _parse_sse(fast_sse.text)
                fast_names = [n for n, _ in fast_events]
                assert fast_names[0] == "session_ready"
                assert fast_names[-1] == "turn_saved"
                assert fast_names.count("sql_executed") == 2
                assert "chart_block" in fast_names
                assert "final_report" in fast_names

                fast_sid = fast_events[0][1]["session_id"]
                cleanup.session_ids.append(fast_sid)
                fast_saved = fast_events[-1][1]
                fast_tid = fast_saved["turn_id"]
                assert fast_saved["is_report"] is True
                assert len(fast_saved["provenance"]) >= 2

                # Verify live Parquet rows (is_snapshot=False).
                live_rows = (
                    await user_a_client.get(
                        f"/api/v1/objects/{fast_obj_id}/rows",
                        params={"turn_id": fast_tid, "limit": 50},
                    )
                ).json()
                assert live_rows["is_snapshot"] is False
                assert live_rows["total_rows"] == 3

                # Expire PG data_objects TTL + remove Parquet file -> transparent snapshot fallback!
                async with pool.engine.begin() as conn:
                    await conn.execute(
                        update(data_objects)
                        .where(data_objects.c.obj_id == fast_obj_id)
                        .values(expires_at=datetime.now(UTC) - timedelta(hours=2))
                    )
                (parquet_dir / f"{fast_obj_id}.parquet").unlink(missing_ok=True)

                snap_rows = (
                    await user_a_client.get(
                        f"/api/v1/objects/{fast_obj_id}/rows",
                        params={"turn_id": fast_tid, "limit": 50},
                    )
                ).json()
                assert snap_rows["is_snapshot"] is True
                assert snap_rows["snapshot_created_at"] is not None
                assert snap_rows["total_rows"] == 3
                assert snap_rows["rows"] == live_rows["rows"]

                # Confirm -> deactivate -> delete the agent-proposed preference via API!
                prefs_before = (await user_a_client.get("/api/v1/preferences")).json()
                assert len(prefs_before["user_preferences"]) == 1
                pref_id = prefs_before["user_preferences"][0]["id"]
                assert prefs_before["user_preferences"][0]["status"] == "proposed"

                assert (
                    await user_a_client.post(
                        f"/api/v1/preferences/{pref_id}/confirm", headers=_CSRF_HEADERS
                    )
                ).json()["status"] == "active"
                assert (
                    await user_a_client.post(
                        f"/api/v1/preferences/{pref_id}/deactivate", headers=_CSRF_HEADERS
                    )
                ).json()["status"] == "dormant"
                assert (
                    await user_a_client.delete(
                        f"/api/v1/preferences/{pref_id}", headers=_CSRF_HEADERS
                    )
                ).status_code == 204

                # --- C. Deep HITL outline_interrupt -> PG resume (Doris + MySQL + DuckDB) ---
                doris_obj = f"{prefix}_deep_doris"
                mysql_obj = f"{prefix}_deep_mysql"
                join_obj = f"{prefix}_deep_join"
                cleanup.obj_ids.extend((doris_obj, mysql_obj, join_obj))

                outline_json = json.dumps(
                    {
                        "objective": "分析项目 5 跨库投放表现与维度关联",
                        "planned_steps": [
                            "查询 Doris 实时表获取各网络花费",
                            "查询 MySQL projects 表并在 DuckDB 联表汇总",
                        ],
                        "target_tables": ["ads_google_ads_realtime_daily", "projects"],
                        "target_metrics": [metric_spend],
                        "planned_charts": ["bar"],
                        "caveats": ["近期数据存在归因延迟"],
                    },
                    ensure_ascii=False,
                )
                llm.push(ModelRole.FAST, _llm_text(ModelRole.FAST, outline_json))

                deep_pause = await user_a_client.post(
                    "/api/v1/chat/stream",
                    json={
                        "question": (
                            f"为什么 AG_Broad_01 cost_micros projects {metric_spend} "
                            "波动？出份分析报告"
                        ),
                        "mode": "deep",
                    },
                    headers=_CSRF_HEADERS,
                )
                assert deep_pause.status_code == 200
                pause_events = _parse_sse(deep_pause.text)
                assert any(n == "outline_interrupt" for n, _ in pause_events)
                deep_sid = pause_events[0][1]["session_id"]
                cleanup.session_ids.append(deep_sid)

                paused_sess = (await user_a_client.get(f"/api/v1/sessions/{deep_sid}")).json()
                assert paused_sess["status"] == "interrupted"
                assert paused_sess["pending_interrupt"]["kind"] == "outline_interrupt"

                def _deep_grounded_answer(
                    messages: list[dict[str, Any]],
                ) -> ChatCompletionResult:
                    rows = _extract_preview_rows(messages, obj_id=join_obj)
                    assert len(rows) >= 1
                    top = rows[0]
                    return _llm_text(
                        ModelRole.REASONING,
                        (
                            f"# 跨库投放深度分析报告\n\n"
                            f"项目「{top['property_name']}」在 {top['ad_network_type']} 渠道的 "
                            f"total_cost_micros 为 {top['total_cost_micros']}。"
                            "注：近期数据存在归因延迟，出价调整事件尚未完成对照验证，仅供参考。"
                        ),
                    )

                llm.push(
                    ModelRole.REASONING,
                    _llm_tools(
                        (
                            "deep_doris",
                            "run_warehouse_sql",
                            {
                                "sql": (
                                    "SELECT project_id, ad_network_type, "
                                    "SUM(cost_micros) AS total_cost_micros "
                                    "FROM ads_google_ads_realtime_daily "
                                    "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-10' "
                                    "GROUP BY project_id, ad_network_type"
                                ),
                                "datasource_id": ds_doris_id,
                                "obj_id": doris_obj,
                            },
                        ),
                        (
                            "deep_mysql",
                            "run_warehouse_sql",
                            {
                                "sql": (
                                    "SELECT id, property_name, platform FROM projects WHERE id = 5"
                                ),
                                "datasource_id": ds_mysql_id,
                                "obj_id": mysql_obj,
                            },
                        ),
                    ),
                    _llm_tools(
                        (
                            "deep_duck",
                            "run_duckdb_sql",
                            {
                                "sql": (
                                    "SELECT p.property_name, d.ad_network_type, "
                                    "d.total_cost_micros "
                                    f"FROM {doris_obj} d JOIN {mysql_obj} p "
                                    "ON d.project_id = p.id "
                                    "ORDER BY d.total_cost_micros DESC"
                                ),
                                "input_obj_ids": [doris_obj, mysql_obj],
                                "output_obj_id": join_obj,
                            },
                        )
                    ),
                    _llm_tools(
                        (
                            "deep_chart",
                            "render_report_block",
                            {
                                "obj_id": join_obj,
                                "chart_type": "bar",
                                "title": "项目 5 分网络花费对比",
                                "encodings": {"x": "ad_network_type", "y": ["total_cost_micros"]},
                            },
                        )
                    ),
                    _deep_grounded_answer,
                )
                llm.push(
                    ModelRole.JUDGE,
                    _llm_text(
                        ModelRole.JUDGE,
                        json.dumps({"passed": True, "findings": []}, ensure_ascii=False),
                    ),
                )

                deep_resume = await user_a_client.post(
                    "/api/v1/chat/resume/stream",
                    json={
                        "session_id": deep_sid,
                        "interrupt_kind": "outline_interrupt",
                        "outline_decision": {"action": "approve"},
                    },
                    headers=_CSRF_HEADERS,
                )
                assert deep_resume.status_code == 200
                resume_events = _parse_sse(deep_resume.text)
                assert resume_events[-1][0] == "turn_saved"
                assert resume_events[-1][1]["is_report"] is True

                done_sess = (await user_a_client.get(f"/api/v1/sessions/{deep_sid}")).json()
                assert done_sess["status"] == "active"
                assert done_sess["pending_interrupt"] is None
                assert len(done_sess["turns"]) == 1
                assert done_sess["turns"][0]["judge_status"] == "passed"

                # --- D. Cross-user IDOR + Admin Audit & Datasource safety + Logout ---
                assert (
                    await user_b_client.post(
                        "/api/v1/auth/login",
                        json={"email": user_b_email, "password": _E2E_USER_CRED},
                        headers=_CSRF_HEADERS,
                    )
                ).status_code == 200
                assert (await user_b_client.get(f"/api/v1/sessions/{fast_sid}")).status_code == 404
                assert (await user_b_client.get(f"/api/v1/reports/{fast_tid}")).status_code == 404
                assert (
                    await user_b_client.get(
                        f"/api/v1/objects/{fast_obj_id}/rows", params={"turn_id": fast_tid}
                    )
                ).status_code == 404

                sql_audit = (
                    await admin_client.get(
                        "/api/v1/admin/audit/sql", params={"user_id": user_a_id, "limit": 20}
                    )
                ).json()
                assert sql_audit["total"] >= 4
                assert any(item["decision"] == "blocked" for item in sql_audit["items"])
                assert any(
                    item["decision"] == "allowed" and item["rls_rewritten"]
                    for item in sql_audit["items"]
                )

                traces = (
                    await admin_client.get(
                        "/api/v1/admin/audit/traces", params={"user_id": user_a_id, "limit": 20}
                    )
                ).json()
                assert traces["total"] >= 2

                ds_assets = (
                    await admin_client.get(
                        "/api/v1/admin/assets/datasources", params={"limit": 100}
                    )
                ).json()
                our_ds = [d for d in ds_assets["items"] if d["id"] in (ds_doris_id, ds_mysql_id)]
                assert len(our_ds) == 2
                for item in our_ds:
                    assert "encrypted_password" not in item
                    assert "password" not in item

                # Logout revokes PG session immediately.
                assert (
                    await user_a_client.post("/api/v1/auth/logout", headers=_CSRF_HEADERS)
                ).status_code == 200
                user_a_client.cookies.set("dp_session", raw_cookie_a)
                assert (await user_a_client.get("/api/v1/auth/me")).status_code == 401

        test_succeeded = True
    finally:
        await _cleanup_all_rows(cleanup)
        residual = await _count_residual(cleanup)
        await pool.dispose()
        if test_succeeded:
            assert all(cnt == 0 for cnt in residual.values()), (
                f"Residual PG test rows remained after teardown: {residual}"
            )
