"""Live end-to-end integration test across PG 17, MySQL (26 tables), and Doris (4 tables)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import Additivity, ChartType
from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher, RowFilter, TableGrant, UserContext
from datapilot.data import (
    DataExecutor,
    DorisAdapter,
    GuardrailContext,
    MySQLAdapter,
    ParquetStore,
    TableGuardrailSpec,
    WarehouseConnectionConfig,
)
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceCreate,
    DatasourceRepository,
    audit_traces,
    data_objects,
    datasources,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    skills,
    sql_audit_logs,
    user_preferences,
)
from datapilot.llm import LlmRouter, LlmSettings
from datapilot.memory import (
    LineageManager,
    LineageStatus,
    PreferenceManager,
    PreferenceScope,
    PreferenceSourceLevel,
    PreferenceStatus,
)
from datapilot.observability import (
    ATTR_DATAPILOT_DEPT_ID,
    ATTR_DATAPILOT_MODE,
    ATTR_DATAPILOT_SESSION_ID,
    ATTR_DATAPILOT_TRACE_ID,
    ATTR_DATAPILOT_USER_ID,
    ATTR_GEN_AI_REQUEST_MODEL,
    ATTR_GEN_AI_SYSTEM,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    AuditStore,
    AuditTraceRecord,
    PostgresSpanExporter,
    SqlAuditRecord,
    setup_telemetry,
    trace_span,
)
from datapilot.semantic import (
    ChartTemplateConfig,
    EmbeddingProvider,
    SemanticDrafter,
    SemanticRetriever,
    SemanticStore,
    SkillDefinition,
    SkillKind,
    SkillRegistry,
    SkillScope,
    parse_doris_create_table,
)

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WAREHOUSE_ENV_PATH = _REPO_ROOT / "deploy" / "test-warehouse" / ".env"
_SKILLS_ROOT = _REPO_ROOT / "skills"

_MYSQL_DS_ID = "e2e-ds-mysql"
_DORIS_DS_ID = "e2e-ds-doris"
_MYSQL_DS_NAME = "e2e_live_mysql"
_DORIS_DS_NAME = "e2e_live_doris"
_METRIC_NAME = "e2e_synthetic_ad_spend_micros"
_RULE_KEY = "e2e_synthetic_micros_rule"
_TERM_NAME = "e2e_synthetic_cost_term"
_USER_ID = "e2e_user_alpha"
_OTHER_USER_ID = "e2e_user_beta"
_DEPT_ID = "e2e_dept_growth"
_SESSION_ID = "e2e_session_foundation"
_TRACE_ID = "e2e_trace_foundation_001"
_OBJ_IDS = ("obj_1", "obj_2", "obj_3")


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


async def _cleanup_e2e_rows(engine: AsyncEngine) -> None:
    """Remove only rows created by this E2E suite so repeated runs are 100% idempotent."""
    async with engine.begin() as conn:
        await conn.execute(delete(sql_audit_logs).where(sql_audit_logs.c.trace_id == _TRACE_ID))
        await conn.execute(delete(audit_traces).where(audit_traces.c.trace_id == _TRACE_ID))
        await conn.execute(
            delete(data_objects).where(
                (data_objects.c.session_id == _SESSION_ID) | data_objects.c.obj_id.in_(_OBJ_IDS)
            )
        )
        await conn.execute(
            delete(user_preferences).where(
                user_preferences.c.owner_id.in_((_USER_ID, _OTHER_USER_ID, _DEPT_ID))
            )
        )
        await conn.execute(
            delete(skills).where(skills.c.owner_id.in_((_USER_ID, _OTHER_USER_ID, _DEPT_ID)))
        )
        await conn.execute(delete(semantic_rules).where(semantic_rules.c.rule_key == _RULE_KEY))
        await conn.execute(delete(semantic_metrics).where(semantic_metrics.c.name == _METRIC_NAME))
        await conn.execute(delete(semantic_terms).where(semantic_terms.c.name == _TERM_NAME))
        await conn.execute(
            delete(semantic_tables).where(
                semantic_tables.c.datasource_id.in_((_MYSQL_DS_ID, _DORIS_DS_ID))
            )
        )
        await conn.execute(
            delete(datasources).where(
                datasources.c.id.in_((_MYSQL_DS_ID, _DORIS_DS_ID))
                | datasources.c.name.in_((_MYSQL_DS_NAME, _DORIS_DS_NAME))
            )
        )


@pytest.mark.integration
async def test_foundation_live_e2e_cold_start_to_audit(tmp_path: Path) -> None:
    """Verify Act 1 (cold-start drafting) and Act 2 (retrieval, execution, lineage, audit)."""
    env = _load_warehouse_env()
    mysql_password = env.get("TEST_MYSQL_PASSWORD")
    if not mysql_password:
        pytest.skip(
            "TEST_MYSQL_PASSWORD not configured in environment or deploy/test-warehouse/.env"
        )
    doris_password = env.get("TEST_DORIS_PASSWORD", "")

    cipher = CredentialCipher([Fernet.generate_key()])
    pool = DatabasePool(DatabaseSettings())
    assert await pool.ping() is True

    telemetry = setup_telemetry("datapilot-foundation-e2e", exporter=PostgresSpanExporter())
    llm_router = LlmRouter(LlmSettings(embed_model=None))

    await _cleanup_e2e_rows(pool.engine)
    try:
        # ------------------------------------------------------------------
        # ACT 1: Encrypted datasources + live generic DDL drafting (30 tables)
        # ------------------------------------------------------------------
        ds_repo = DatasourceRepository(pool.engine, cipher)
        saved_mysql = await ds_repo.save(
            DatasourceCreate(
                id=_MYSQL_DS_ID,
                name=_MYSQL_DS_NAME,
                dialect="mysql",
                host=env.get("TEST_MYSQL_HOST", "127.0.0.1"),
                port=int(env.get("TEST_MYSQL_PORT", "13306")),
                username=env.get("TEST_MYSQL_USER", "root"),
                password=SecretStr(mysql_password),
                database=env.get("TEST_MYSQL_DB", "tianji_bi"),
                query_timeout_sec=15,
            )
        )
        saved_doris = await ds_repo.save(
            DatasourceCreate(
                id=_DORIS_DS_ID,
                name=_DORIS_DS_NAME,
                dialect="doris",
                host=env.get("TEST_DORIS_HOST", "127.0.0.1"),
                port=int(env.get("TEST_DORIS_PORT", "19030")),
                username=env.get("TEST_DORIS_USER", "root"),
                password=SecretStr(doris_password),
                database=env.get("TEST_DORIS_DB", "tianji_bi"),
                query_timeout_sec=20,
            )
        )
        assert saved_mysql.id == _MYSQL_DS_ID
        assert saved_doris.id == _DORIS_DS_ID

        async with pool.engine.connect() as conn:
            raw_rows = (
                (
                    await conn.execute(
                        select(datasources.c.id, datasources.c.encrypted_password).where(
                            datasources.c.id.in_((_MYSQL_DS_ID, _DORIS_DS_ID))
                        )
                    )
                )
                .mappings()
                .all()
            )
        raw_cipher_by_id = {str(r["id"]): str(r["encrypted_password"]) for r in raw_rows}
        assert raw_cipher_by_id[_MYSQL_DS_ID] != mysql_password
        assert mysql_password not in raw_cipher_by_id[_MYSQL_DS_ID]
        assert cipher.decrypt(raw_cipher_by_id[_MYSQL_DS_ID]) == mysql_password
        assert raw_cipher_by_id[_DORIS_DS_ID].startswith("gAAAAA")
        assert cipher.decrypt(raw_cipher_by_id[_DORIS_DS_ID]) == doris_password

        mysql_conn_cfg = await ds_repo.get_connection_config(_MYSQL_DS_ID)
        doris_conn_cfg = await ds_repo.get_connection_config(_DORIS_DS_ID)
        assert isinstance(mysql_conn_cfg, WarehouseConnectionConfig)
        assert isinstance(doris_conn_cfg, WarehouseConnectionConfig)

        mysql_adapter = MySQLAdapter(mysql_conn_cfg, cipher)
        doris_adapter = DorisAdapter(doris_conn_cfg, cipher)
        assert await mysql_adapter.ping() is True
        assert await doris_adapter.ping() is True

        # Safe show_create_table enforces forbidden_catalogs on live Doris adapter.
        with pytest.raises(FailClosedError) as cat_err:
            await doris_adapter.show_create_table("mysql_catalog.orders")
        assert cat_err.value.code == "FORBIDDEN_CATALOG_ACCESS"

        live_doris_ddl = await doris_adapter.show_create_table("ads_google_ads_realtime_daily")
        assert "UNIQUE KEY" in live_doris_ddl.upper()
        # Verify Doris parser handles both live UNIQUE KEY DDL and RANGE PARTITION BY clauses.
        partitioned_probe_ddl = live_doris_ddl.replace(
            "DISTRIBUTED BY HASH",
            "PARTITION BY RANGE(`stat_date`) ()\nDISTRIBUTED BY HASH",
            1,
        )
        parsed_partitioned = parse_doris_create_table(partitioned_probe_ddl)
        assert parsed_partitioned.storage_model == "UNIQUE"
        assert parsed_partitioned.partition_column == "stat_date"

        mysql_draft = await SemanticDrafter(
            mysql_adapter, datasource_id=_MYSQL_DS_ID
        ).draft_tables()
        doris_draft = await SemanticDrafter(
            doris_adapter, datasource_id=_DORIS_DS_ID
        ).draft_tables()
        assert mysql_draft.errors == ()
        assert doris_draft.errors == ()
        assert mysql_draft.sampling_circuit_opened is False
        assert doris_draft.sampling_circuit_opened is False
        assert len(mysql_draft.tables) == 26
        assert len(doris_draft.tables) == 4

        store = SemanticStore(pool.engine)
        mysql_upsert = await store.upsert_draft_result(mysql_draft)
        doris_upsert = await store.upsert_draft_result(doris_draft)
        assert mysql_upsert["tables_upserted"] == 26
        assert doris_upsert["tables_upserted"] == 4

        exported = await store.export_bundle()
        e2e_tables = [
            tbl for tbl in exported.tables if tbl.datasource_id in (_MYSQL_DS_ID, _DORIS_DS_ID)
        ]
        assert len(e2e_tables) == 30
        assert all(tbl.status == "draft" for tbl in e2e_tables)

        by_ds_fqn = {(tbl.datasource_id, tbl.table_fqn): tbl for tbl in e2e_tables}
        doris_rt = by_ds_fqn[(_DORIS_DS_ID, "ads_google_ads_realtime_daily")]
        assert doris_rt.storage_model == "UNIQUE"
        assert doris_rt.primary_key[:2] == ("stat_date", "project_id")
        assert "stat_date" in doris_rt.time_columns
        doris_mv = by_ds_fqn[(_DORIS_DS_ID, "mv_ads_material_performance")]
        assert doris_mv.storage_model == "DUPLICATE"
        assert "stat_date" in doris_mv.primary_key

        mysql_projects = by_ds_fqn[(_MYSQL_DS_ID, "projects")]
        assert mysql_projects.primary_key == ("id",)
        assert mysql_projects.storage_model == "INNODB"
        drafted_project_pii = frozenset(
            col.column_name for col in mysql_projects.columns if col.is_pii
        )
        assert {
            "ga_secret_file_name",
            "ads_secret_file_name",
            "bq_secret_file_name",
            "admob_secret_file_name",
        }.issubset(drafted_project_pii)

        # Verify non-PII value_anchors persisted cleanly in PG 17.
        e2e_table_ids = {tbl.id for tbl in e2e_tables}
        e2e_anchors = [a for a in exported.value_anchors if a.table_id in e2e_table_ids]
        assert len(e2e_anchors) > 0
        pii_col_keys = {
            (tbl.id, col.column_name)
            for tbl in e2e_tables
            for col in tbl.columns
            if col.is_pii or col.is_forbidden
        }
        assert all((a.table_id, a.column_name) not in pii_col_keys for a in e2e_anchors)
        assert any(
            a.table_fqn == "ads_google_ads_realtime_daily"
            and a.column_name == "ad_group_name"
            and a.raw_value == "AG_Broad_01"
            for a in e2e_anchors
        )

        # ------------------------------------------------------------------
        # ACT 2a: Synthetic metric YAML import + certify + check_answerable
        # ------------------------------------------------------------------
        synthetic_yaml = f"""
semantic_version: v1
terms:
  - name: {_TERM_NAME}
    display_name: Synthetic Cost Term
    description: Synthetic glossary entry bound to drafted realtime ads table.
    synonyms: [ad_cost_micros]
    related_tables: [ads_google_ads_realtime_daily]
    related_columns: [cost_micros]
    status: certified
metrics:
  - name: {_METRIC_NAME}
    display_name: Synthetic Ad Spend Micros
    description: Additive sum of raw micros cost for live E2E verification.
    synonyms: [synthetic_spend, cost_micros]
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
  - rule_key: {_RULE_KEY}
    name: Synthetic Micros Scaling Rule
    description: Divide raw micros by 1,000,000 when converting to major currency units.
    rule_type: calculation
    rule_body: Always divide cost_micros by 1000000.0 after SUM aggregation.
    applies_to_tables: [ads_google_ads_realtime_daily]
    applies_to_metrics: [{_METRIC_NAME}]
    severity: warning
    status: active
"""
        imported = await store.import_yaml(synthetic_yaml)
        assert imported["metrics"] == 1
        assert imported["rules"] == 1
        assert imported["terms"] == 1
        assert await store.certify_metric(_METRIC_NAME) is True

        assert isinstance(llm_router, EmbeddingProvider)
        assert llm_router.is_embed_configured is False
        assert await llm_router.embed_if_configured(["probe"]) is None

        retriever = SemanticRetriever(pool.engine, embedder=llm_router)
        refused = await retriever.check_answerable("线下门店租金")
        assert refused.answerable is False
        assert refused.coverage == 0.0
        assert "线下门店租金" in refused.missing_entities

        # Value-anchor rescue ("AG_Broad_01" exists only in value_anchors) + real column.
        anchor_only = await retriever.check_answerable("AG_Broad_01")
        assert anchor_only.answerable is True
        assert anchor_only.coverage == 1.0
        combined = await retriever.check_answerable("AG_Broad_01 cost_micros")
        assert combined.answerable is True
        assert combined.coverage == 1.0
        assert combined.missing_entities == ()

        # ------------------------------------------------------------------
        # ACT 2b: No-Embed hybrid retrieval + TableGuardrailSpec + catalog
        # ------------------------------------------------------------------
        doris_retrieved = await retriever.retrieve_context(
            f"AG_Broad_01 {_METRIC_NAME} cost_micros"
        )
        assert any(t.table_fqn == "ads_google_ads_realtime_daily" for t in doris_retrieved.tables)
        assert "ads_google_ads_realtime_daily" in doris_retrieved.table_specs
        doris_spec = doris_retrieved.table_specs["ads_google_ads_realtime_daily"]
        assert isinstance(doris_spec, TableGuardrailSpec)
        assert doris_spec.column_additivity.get("cost_micros") is Additivity.ADDITIVE
        assert "stat_date" in doris_spec.time_columns
        assert any(a.raw_value == "AG_Broad_01" for a in doris_retrieved.value_anchors)
        assert any(
            m.name == _METRIC_NAME and m.status == "certified" for m in doris_retrieved.metrics
        )
        assert any(r.rule_key == _RULE_KEY for r in doris_retrieved.rules)
        assert 30 <= len(doris_retrieved.catalog_directory) <= 50

        mysql_retrieved = await retriever.retrieve_context(
            "projects property_name", datasource_id=_MYSQL_DS_ID
        )
        assert "projects" in mysql_retrieved.table_specs
        mysql_spec = mysql_retrieved.table_specs["projects"]
        assert isinstance(mysql_spec, TableGuardrailSpec)
        assert len(mysql_retrieved.catalog_directory) == 26

        # ------------------------------------------------------------------
        # ACT 2c: PreferenceManager on live PG 17
        # ------------------------------------------------------------------
        pref_mgr = PreferenceManager(pool.engine)
        dept_curr = await pref_mgr.propose(
            PreferenceScope.DEPARTMENT, _DEPT_ID, "display.currency", "USD"
        )
        assert dept_curr.status is PreferenceStatus.PROPOSED
        await pref_mgr.confirm(dept_curr.id)
        dept_tz = await pref_mgr.propose(
            PreferenceScope.DEPARTMENT, _DEPT_ID, "display.timezone", "Asia/Shanghai"
        )
        await pref_mgr.confirm(dept_tz.id)

        user_v1 = await pref_mgr.propose(PreferenceScope.USER, _USER_ID, "display.currency", "CNY")
        assert user_v1.status is PreferenceStatus.PROPOSED
        # Unconfirmed proposed user preference must not override confirmed department preference.
        pre_confirm = {
            p.preference_key: p for p in await pref_mgr.load_active_preferences(_USER_ID, _DEPT_ID)
        }
        assert pre_confirm["display.currency"].preference_value == "USD"
        assert pre_confirm["display.currency"].source_level is PreferenceSourceLevel.DEPARTMENT

        await pref_mgr.confirm(user_v1.id)
        user_v2 = await pref_mgr.propose(PreferenceScope.USER, _USER_ID, "display.currency", "HKD")
        activated_v2 = await pref_mgr.confirm(user_v2.id)
        assert activated_v2.status is PreferenceStatus.ACTIVE
        reloaded_v1 = await pref_mgr.get(user_v1.id)
        assert reloaded_v1 is not None
        assert reloaded_v1.status is PreferenceStatus.SUPERSEDED
        assert reloaded_v1.superseded_by == activated_v2.id

        resolved_default = {
            p.preference_key: p for p in await pref_mgr.load_active_preferences(_USER_ID, _DEPT_ID)
        }
        assert resolved_default["display.currency"].preference_value == "HKD"
        assert resolved_default["display.currency"].source_level is PreferenceSourceLevel.USER
        assert resolved_default["display.timezone"].preference_value == "Asia/Shanghai"
        assert resolved_default["display.timezone"].source_level is PreferenceSourceLevel.DEPARTMENT

        resolved_turn = {
            p.preference_key: p
            for p in await pref_mgr.load_active_preferences(
                _USER_ID, _DEPT_ID, current_instructions={"display.currency": "EUR"}
            )
        }
        assert resolved_turn["display.currency"].preference_value == "EUR"
        assert (
            resolved_turn["display.currency"].source_level
            is PreferenceSourceLevel.CURRENT_INSTRUCTION
        )

        with pytest.raises(FailClosedError) as pref_err:
            await pref_mgr.propose(PreferenceScope.USER, _USER_ID, "metric.roas", "cost / rev")
        assert pref_err.value.code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"

        # ------------------------------------------------------------------
        # ACT 2d: SkillRegistry on live PG 17 (7 built-ins + override + XSS)
        # ------------------------------------------------------------------
        registry = SkillRegistry(_SKILLS_ROOT, engine=pool.engine)
        all_builtin = await registry.list_skills(user_id=_USER_ID, department_id=_DEPT_ID)
        assert len(all_builtin) == 7

        base_dual = await registry.get_skill(
            "dual_axis_spend_rate", user_id=_USER_ID, department_id=_DEPT_ID
        )
        assert base_dual is not None
        assert base_dual.scope is SkillScope.BUILTIN

        user_override = SkillDefinition(
            skill_key="dual_axis_spend_rate",
            kind=SkillKind.CHART,
            scope=SkillScope.USER,
            owner_id=_USER_ID,
            name="E2E Custom User Dual Axis",
            description="User-scoped PG override for dual axis chart template.",
            content_markdown="# Custom User Dual Axis\n\nUse compact currency labels.",
            chart_config=ChartTemplateConfig(
                chart_type=ChartType.DUAL_AXIS,
                palette=("#1D4ED8", "#EA580C"),
                required_encodings=("x", "y", "y2"),
                y_axis_format="currency",
                y2_axis_format="percent",
            ),
            version=2,
            created_by=_USER_ID,
        )
        await registry.save_pg_skill(user_override)
        resolved_skill = await registry.get_skill(
            "dual_axis_spend_rate", user_id=_USER_ID, department_id=_DEPT_ID
        )
        assert resolved_skill is not None
        assert resolved_skill.scope is SkillScope.USER
        assert resolved_skill.name == "E2E Custom User Dual Axis"

        other_user_skill = await registry.get_skill(
            "dual_axis_spend_rate", user_id=_OTHER_USER_ID, department_id=_DEPT_ID
        )
        assert other_user_skill is not None
        assert other_user_skill.scope is SkillScope.BUILTIN

        assert (
            await registry.deactivate_pg_skill(
                "dual_axis_spend_rate", SkillScope.USER, owner_id=_USER_ID
            )
            is True
        )
        fallback_skill = await registry.get_skill(
            "dual_axis_spend_rate", user_id=_USER_ID, department_id=_DEPT_ID
        )
        assert fallback_skill is not None
        assert fallback_skill.scope is SkillScope.BUILTIN

        for malicious_kwargs in (
            {"content_markdown": "Safe text <script>alert(1)</script>"},
            {
                "config_json": {
                    "chart_type": "bar",
                    "x_axis_label": "function(v) { return v; }",
                }
            },
            {"content_markdown": "Step 1: import os and read secrets"},
        ):
            with pytest.raises(ValidationError):
                SkillDefinition(
                    skill_key="malicious_probe",
                    kind=SkillKind.ANALYSIS
                    if "content_markdown" in malicious_kwargs
                    else SkillKind.CHART,
                    scope=SkillScope.USER,
                    owner_id=_USER_ID,
                    name="Malicious Probe",
                    **malicious_kwargs,
                )

        # ------------------------------------------------------------------
        # ACT 2e + 2f: Step 1 DataExecutor + LineageManager + OTel + AuditStore
        # ------------------------------------------------------------------
        executor = DataExecutor(ParquetStore(tmp_path / "e2e_parquet"))
        doris_guard_ctx = GuardrailContext(
            dialect="doris",
            user_context=UserContext(
                user_id=_USER_ID,
                dept_id=_DEPT_ID,
                table_grants={
                    "ads_google_ads_realtime_daily": TableGrant(
                        allowed_columns=frozenset(
                            {
                                "stat_date",
                                "project_id",
                                "ad_network_type",
                                "cost_micros",
                                "clicks",
                            }
                        ),
                        row_filters=(RowFilter(column="project_id", op="eq", values=(5,)),),
                    )
                },
            ),
            visible_tables=frozenset({"ads_google_ads_realtime_daily"}),
            table_specs={"ads_google_ads_realtime_daily": doris_spec},
        )
        mysql_guard_ctx = GuardrailContext(
            dialect="mysql",
            user_context=UserContext(
                user_id=_USER_ID,
                dept_id=_DEPT_ID,
                table_grants={
                    "projects": TableGrant(
                        allowed_columns=frozenset({"id", "property_name", "platform"}),
                        pii_columns=drafted_project_pii,
                    )
                },
            ),
            visible_tables=frozenset({"projects"}),
            table_specs={"projects": mysql_spec},
        )

        doris_raw_sql = (
            "SELECT project_id, ad_network_type, "
            "SUM(cost_micros) AS total_cost_micros, SUM(clicks) AS total_clicks "
            "FROM ads_google_ads_realtime_daily "
            "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-17' "
            "GROUP BY project_id, ad_network_type"
        )
        mysql_raw_sql = "SELECT id, property_name, platform FROM projects WHERE id = 5"
        blocked_raw_sql = "SELECT id, ads_secret_file_name FROM projects WHERE id = 5"

        started_at = datetime.now(UTC)
        with trace_span(
            telemetry.tracer,
            "e2e.foundation_request",
            attributes={
                ATTR_DATAPILOT_TRACE_ID: _TRACE_ID,
                ATTR_DATAPILOT_SESSION_ID: _SESSION_ID,
                ATTR_DATAPILOT_USER_ID: _USER_ID,
                ATTR_DATAPILOT_DEPT_ID: _DEPT_ID,
                ATTR_DATAPILOT_MODE: "fast",
            },
        ):
            with trace_span(
                telemetry.tracer,
                "e2e.doris_query",
                attributes={
                    ATTR_GEN_AI_SYSTEM: "openai",
                    ATTR_GEN_AI_REQUEST_MODEL: "e2e-fast",
                    ATTR_GEN_AI_USAGE_INPUT_TOKENS: 120,
                    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS: 45,
                },
            ):
                obj1_res = await executor.run_warehouse_sql(
                    doris_raw_sql,
                    doris_adapter,
                    doris_guard_ctx,
                    obj_id="obj_1",
                    column_additivity={
                        "total_cost_micros": Additivity.ADDITIVE,
                        "total_clicks": Additivity.ADDITIVE,
                    },
                )

            with trace_span(telemetry.tracer, "e2e.mysql_query"):
                obj2_res = await executor.run_warehouse_sql(
                    mysql_raw_sql,
                    mysql_adapter,
                    mysql_guard_ctx,
                    obj_id="obj_2",
                )

            with pytest.raises(FailClosedError) as blocked_exc:
                with trace_span(telemetry.tracer, "e2e.blocked_pii_query"):
                    await executor.run_warehouse_sql(
                        blocked_raw_sql,
                        mysql_adapter,
                        mysql_guard_ctx,
                        obj_id="obj_blocked",
                    )

            with trace_span(telemetry.tracer, "e2e.duckdb_join"):
                obj3_res = executor.run_duckdb_sql(
                    (
                        "SELECT p.property_name, d.ad_network_type, "
                        "d.total_cost_micros, d.total_clicks "
                        "FROM obj_1 d JOIN obj_2 p ON d.project_id = p.id "
                        "ORDER BY d.total_cost_micros DESC"
                    ),
                    [obj1_res.meta, obj2_res.meta],
                    output_obj_id="obj_3",
                )

        assert obj1_res.guardrail.rewritten_rls is True
        assert obj1_res.meta.row_count > 0
        assert Path(obj1_res.meta.parquet_uri).name == "obj_1.parquet"
        assert Path(obj1_res.meta.parquet_uri).is_file()
        assert obj2_res.meta.row_count == 1
        assert Path(obj2_res.meta.parquet_uri).name == "obj_2.parquet"
        assert Path(obj2_res.meta.parquet_uri).is_file()
        assert obj3_res.meta.source_kind == "duckdb"
        assert obj3_res.meta.upstream_ids == ("obj_1", "obj_2")
        assert obj3_res.meta.row_count > 0
        assert Path(obj3_res.meta.parquet_uri).name == "obj_3.parquet"
        assert Path(obj3_res.meta.parquet_uri).is_file()

        # Persist lineage DAG in PG 17 and verify selective downstream invalidation.
        lineage_mgr = LineageManager(pool.engine)
        await lineage_mgr.record_object(obj1_res.meta, session_id=_SESSION_ID, user_id=_USER_ID)
        await lineage_mgr.record_object(obj2_res.meta, session_id=_SESSION_ID, user_id=_USER_ID)
        await lineage_mgr.record_object(obj3_res.meta, session_id=_SESSION_ID, user_id=_USER_ID)

        plan = await lineage_mgr.apply_invalidation(_SESSION_ID, changed_obj_ids=["obj_2"])
        assert "obj_1" in plan.reusable_ids
        assert "obj_2" in plan.stale_ids
        assert "obj_3" in plan.stale_ids
        assert "obj_1" not in plan.stale_ids

        persisted_lineage = {
            rec.meta.obj_id: rec for rec in await lineage_mgr.list_session_objects(_SESSION_ID)
        }
        assert persisted_lineage["obj_1"].status is LineageStatus.ACTIVE
        assert persisted_lineage["obj_2"].status is LineageStatus.STALE
        assert persisted_lineage["obj_2"].stale_reason == "modified"
        assert persisted_lineage["obj_3"].status is LineageStatus.STALE
        assert persisted_lineage["obj_3"].stale_reason == "upstream_stale:obj_2"

        # Save AuditTraceRecord, flush OTel spans, and save allowed + blocked SQL audit records.
        audit_store = AuditStore(pool.engine)
        await audit_store.save_trace(
            AuditTraceRecord(
                trace_id=_TRACE_ID,
                session_id=_SESSION_ID,
                user_id=_USER_ID,
                dept_id=_DEPT_ID,
                request_text="AG_Broad_01 synthetic ad spend joined with projects",
                mode="fast",
                status="ok",
                total_tokens=165,
                prompt_tokens=120,
                completion_tokens=45,
                latency_ms=round(obj1_res.elapsed_ms + obj2_res.elapsed_ms, 3),
                started_at=started_at,
                finished_at=datetime.now(UTC),
            )
        )
        flushed_traces = await telemetry.exporter.flush_to_store(audit_store, trace_id=_TRACE_ID)
        assert len(flushed_traces) == 1

        blocked_err = blocked_exc.value
        await audit_store.save_sql_log(
            SqlAuditRecord(
                trace_id=_TRACE_ID,
                session_id=_SESSION_ID,
                user_id=_USER_ID,
                datasource_id=_DORIS_DS_ID,
                dialect="doris",
                raw_sql=doris_raw_sql,
                rewritten_sql=obj1_res.guardrail.safe_sql,
                accessed_tables=list(obj1_res.guardrail.referenced_tables),
                rls_rewritten=obj1_res.guardrail.rewritten_rls,
                decision="allowed",
                row_count=obj1_res.meta.row_count,
                elapsed_ms=obj1_res.elapsed_ms,
            )
        )
        await audit_store.save_sql_log(
            SqlAuditRecord(
                trace_id=_TRACE_ID,
                session_id=_SESSION_ID,
                user_id=_USER_ID,
                datasource_id=_MYSQL_DS_ID,
                dialect="mysql",
                raw_sql=blocked_raw_sql,
                rewritten_sql=None,
                accessed_tables=["projects"],
                rls_rewritten=False,
                decision="blocked",
                block_gate="column_security",
                block_code=blocked_err.code,
                error_message=blocked_err.message,
            )
        )

        loaded_trace = await audit_store.get_trace(_TRACE_ID)
        assert loaded_trace is not None
        assert loaded_trace.trace_id == _TRACE_ID
        assert loaded_trace.total_tokens == 165
        span_names = {str(span["name"]) for span in loaded_trace.spans_json}
        assert {
            "e2e.foundation_request",
            "e2e.doris_query",
            "e2e.mysql_query",
            "e2e.blocked_pii_query",
            "e2e.duckdb_join",
        }.issubset(span_names)

        loaded_logs = await audit_store.list_sql_logs(_TRACE_ID)
        assert len(loaded_logs) == 2
        allowed_log = next(item for item in loaded_logs if item.decision == "allowed")
        blocked_log = next(item for item in loaded_logs if item.decision == "blocked")
        assert allowed_log.trace_id == loaded_trace.trace_id == blocked_log.trace_id
        assert allowed_log.rls_rewritten is True
        assert allowed_log.rewritten_sql == obj1_res.guardrail.safe_sql
        assert "project_id = 5" in (allowed_log.rewritten_sql or "").lower()
        assert blocked_log.rewritten_sql is None
        assert blocked_log.block_gate == "column_security"
        assert blocked_log.block_code == blocked_err.code
    finally:
        telemetry.shutdown()
        await llm_router.aclose()
        await _cleanup_e2e_rows(pool.engine)
        await pool.dispose()
