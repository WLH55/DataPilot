"""Live PostgreSQL 17 L2 integration tests for Change 1 platform governance console."""

from __future__ import annotations

import os
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from sqlalchemy import delete

from datapilot.api.app import create_app
from datapilot.api.auth import LocalPasswordAuthProvider
from datapilot.api.config import ApiSettings
from datapilot.api.deps import WorkbenchRuntime
from datapilot.api.runtime_reload import RuntimeReloader
from datapilot.api.store import WorkbenchStore
from datapilot.core.security import CredentialCipher
from datapilot.data import WarehouseAdapter
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceRepository,
    LlmConfigRepository,
    datasources,
    departments,
    llm_model_configs,
    roles,
    semantic_fewshots,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    users,
)
from datapilot.llm import LlmRouter, LlmSettings
from datapilot.semantic import SemanticStore

CSRF = {"X-Requested-With": "DataPilot", "Origin": "http://localhost:3000"}
_PW = "LiveGovTest#2026"


def _load_pg_url() -> str:
    env_url = os.environ.get("DATAPILOT_DATABASE_URL")
    if env_url:
        return env_url
    from dotenv import dotenv_values

    vals = dotenv_values(".env")
    return str(
        vals.get("DATAPILOT_DATABASE_URL")
        or "postgresql+psycopg://datapilot:datapilot_dev_local@127.0.0.1:15432/datapilot"
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_pg_governance_departments_datasources_models_and_semantic_import() -> None:
    """Exercise full PG 17 governance stack and clean up with zero residual test rows."""
    tag = uuid.uuid4().hex[:8]
    db_settings = DatabaseSettings(database_url=_load_pg_url())
    pool = DatabasePool(db_settings)
    cipher = CredentialCipher([Fernet.generate_key().decode("ascii")])
    store = WorkbenchStore(pool.engine)
    ds_repo = DatasourceRepository(pool.engine, cipher)
    llm_repo = LlmConfigRepository(pool.engine, cipher)
    sem_store = SemanticStore(pool.engine)
    env_llm = LlmSettings()
    llm_router = LlmRouter(env_llm)
    adapters: dict[str, WarehouseAdapter] = {}
    reloader = RuntimeReloader(
        adapters=adapters,
        datasource_repo=ds_repo,
        cipher=cipher,
        llm_config_repo=llm_repo,
        llm_router=llm_router,
        env_llm_settings=env_llm,
    )
    settings = ApiSettings(app_env="test", allowed_origins=("http://localhost:3000",))
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
        semantic_store=sem_store,
        datasource_repo=ds_repo,
        llm_config_repo=llm_repo,
        llm_router=llm_router,
        env_llm_settings=env_llm,
        runtime_reloader=reloader,
        cipher=cipher,
        adapters=adapters,
    )
    app = create_app(runtime=runtime, settings=settings)

    admin_email = f"gov_admin_{tag}@test.local"
    lead_email = f"gov_lead_{tag}@test.local"
    mem_email = f"gov_mem_{tag}@test.local"
    dept_key = f"gov_dept_{tag}"
    ds_name = f"gov_doris_{tag}"
    tbl_fqn = f"tianji_bi.gov_tbl_{tag}"
    metric_name = f"gov_metric_{tag}"
    rule_key = f"gov_rule_{tag}"
    shot_q = f"gov question {tag}"
    role_key = f"{dept_key}_analyst"

    try:
        # Create test super-admin directly so existing users in dev DB are untouched.
        from datapilot.api.auth import hash_password

        await store.create_user(
            email=admin_email,
            display_name="Gov Admin",
            password_hash=hash_password(_PW),
            is_admin=True,
            status="active",
        )

        async with (
            httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as adm,
            httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as lead,
            httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as mem,
        ):
            assert (
                await adm.post(
                    "/api/v1/auth/login",
                    json={"email": admin_email, "password": _PW},
                    headers=CSRF,
                )
            ).status_code == 200

            # 1. Datasource CRUD + hot reload into runtime adapters.
            ds_create = await adm.post(
                "/api/v1/admin/datasources",
                json={
                    "name": ds_name,
                    "dialect": "doris",
                    "host": "127.0.0.1",
                    "port": 19030,
                    "username": "root",
                    "password": "",
                    "database": "tianji_bi",
                },
                headers=CSRF,
            )
            assert ds_create.status_code == 201
            ds_id = ds_create.json()["id"]
            assert ds_id in adapters
            assert "password" not in ds_create.json()

            # 2. Semantic YAML dry-run + idempotent double commit.
            yaml_doc = f"""
version: "1.0"
datasource: "{ds_name}"
domain: "realtime"
tables:
  - table_fqn: "{tbl_fqn}"
    display_name: "Gov Table"
    table_role: "fact"
    columns:
      - column_name: "stat_date"
        data_type: "date"
        logical_type: "temporal"
      - column_name: "cost_micros"
        data_type: "bigint"
        logical_type: "numeric"
        additivity: "additive"
metrics:
  - name: "{metric_name}"
    display_name: "Gov Cost"
    expression: "SUM(cost_micros)/1e6"
    additivity: "additive"
rules:
  - rule_key: "{rule_key}"
    name: "Gov Rule"
    rule_body: "Always divide micros by 1e6."
    applies_to_tables: ["{tbl_fqn}"]
fewshots:
  - question: "{shot_q}"
    sql: "SELECT stat_date FROM {tbl_fqn}"
    dialect: "doris"
    referenced_tables: ["{tbl_fqn}"]
"""
            dry = await adm.post(
                "/api/v1/admin/semantic/import",
                json={"content": yaml_doc, "dry_run": True},
                headers=CSRF,
            )
            assert dry.status_code == 200
            assert dry.json()["counts"]["tables"] == 1

            c1 = await adm.post(
                "/api/v1/admin/semantic/import",
                json={"content": yaml_doc, "dry_run": False},
                headers=CSRF,
            )
            assert c1.status_code == 200
            c2 = await adm.post(
                "/api/v1/admin/semantic/import",
                json={"content": yaml_doc, "dry_run": False},
                headers=CSRF,
            )
            assert c2.status_code == 200

            # 3. Two-tier department create -> invite -> join -> ceiling -> role -> member grant.
            assert (
                await lead.post(
                    "/api/v1/auth/register",
                    json={"email": lead_email, "display_name": "Lead", "password": _PW},
                    headers=CSRF,
                )
            ).status_code == 201
            dept_res = await lead.post(
                "/api/v1/departments",
                json={"display_name": f"Dept {tag}", "dept_key": dept_key},
                headers=CSRF,
            )
            assert dept_res.status_code == 201
            dept_id = dept_res.json()["id"]

            inv = await lead.post(
                f"/api/v1/departments/{dept_id}/invitations",
                json={"max_uses": 2, "expires_in_hours": 12},
                headers=CSRF,
            )
            assert inv.status_code == 201
            inv_code = inv.json()["code"]

            reg_m = await mem.post(
                "/api/v1/auth/register",
                json={
                    "email": mem_email,
                    "display_name": "Member",
                    "password": _PW,
                    "invite_code": inv_code,
                },
                headers=CSRF,
            )
            assert reg_m.status_code == 201
            mem_id = reg_m.json()["id"]
            assert reg_m.json()["dept_id"] == dept_id

            # Super-admin sets ceiling on dept.
            assert (
                await adm.put(
                    f"/api/v1/admin/departments/{dept_id}/table-grants",
                    json={
                        "table_grants": [
                            {
                                "table_fqn": tbl_fqn,
                                "allowed_columns": ["stat_date", "cost_micros"],
                                "pii_columns": [],
                                "allow_all_columns": False,
                            }
                        ]
                    },
                    headers=CSRF,
                )
            ).status_code == 200

            role_res = await lead.post(
                f"/api/v1/departments/{dept_id}/roles",
                json={
                    "role_key": "analyst",
                    "display_name": "Dept Analyst",
                    "table_grants": [
                        {
                            "table_fqn": tbl_fqn,
                            "allowed_columns": ["stat_date", "cost_micros"],
                            "allow_all_rows": True,
                        }
                    ],
                },
                headers=CSRF,
            )
            assert role_res.status_code == 201
            rid = role_res.json()["id"]

            assert (
                await lead.put(
                    f"/api/v1/departments/{dept_id}/members/{mem_id}/permissions",
                    json={"role_ids": [rid]},
                    headers=CSRF,
                )
            ).status_code == 200

            me_m = await mem.get("/api/v1/auth/me")
            assert me_m.status_code == 200
            assert [g["table_fqn"] for g in me_m.json()["table_grants_summary"]] == [tbl_fqn]

            # 4. Save encrypted DB model config & verify LlmRouter hot reload.
            m_save = await adm.put(
                "/api/v1/admin/models",
                json={
                    "slots": [
                        {
                            "role_key": "fast",
                            "enabled": True,
                            "base_url": "https://openrouter.ai/api/v1",
                            "api_key": "sk-test-gov-live-12345678",
                            "model": "test-fast-model",
                        }
                    ]
                },
                headers=CSRF,
            )
            assert m_save.status_code == 200
            assert "sk-test-gov-live-12345678" not in m_save.text
            assert llm_router.settings.fast_model == "test-fast-model"
    finally:
        async with pool.engine.begin() as conn:
            await conn.execute(
                delete(llm_model_configs).where(llm_model_configs.c.role_key == "fast")
            )
            await conn.execute(
                delete(semantic_fewshots).where(semantic_fewshots.c.question == shot_q)
            )
            await conn.execute(delete(semantic_rules).where(semantic_rules.c.rule_key == rule_key))
            await conn.execute(
                delete(semantic_metrics).where(semantic_metrics.c.name == metric_name)
            )
            await conn.execute(
                delete(semantic_tables).where(semantic_tables.c.table_fqn == tbl_fqn)
            )
            await conn.execute(delete(datasources).where(datasources.c.name == ds_name))
            await conn.execute(delete(roles).where(roles.c.role_key == role_key))
            await conn.execute(delete(departments).where(departments.c.dept_key == dept_key))
            await conn.execute(
                delete(users).where(users.c.email.in_([admin_email, lead_email, mem_email]))
            )
        await llm_router.aclose()
        await pool.dispose()
