"""L1 offline unit & security red-team tests for platform governance console."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from pydantic import SecretStr

from datapilot.api.app import create_app
from datapilot.api.auth import LocalPasswordAuthProvider, hash_password
from datapilot.api.bootstrap import ensure_default_roles
from datapilot.api.config import ApiSettings
from datapilot.api.deps import WorkbenchRuntime
from datapilot.api.rbac import (
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    resolve_user_context,
)
from datapilot.core.errors import RecoverableToolError
from datapilot.core.security import CredentialCipher, RowFilter
from datapilot.db.llm_configs import (
    LlmConfigRepository,
    LlmModelConfigRecord,
    LlmRoleSlot,
    mask_api_key_preview,
)
from datapilot.llm import LlmRouter, LlmSettings, ModelRole
from datapilot.semantic.store import parse_semantic_bundle_payload
from tests.unit.fake_store import FakeWorkbenchStore

CSRF_HEADERS = {"X-Requested-With": "DataPilot", "Origin": "http://localhost:3000"}
_PW = "GovernancePass#2026"


async def _build_admin_app() -> tuple[Any, FakeWorkbenchStore]:
    settings = ApiSettings(app_env="test", allowed_origins=("http://localhost:3000",))
    store: Any = FakeWorkbenchStore()
    roles_map = await ensure_default_roles(store)
    await store.create_user_with_access(
        email="admin@co.com",
        display_name="Admin",
        password_hash=hash_password(_PW),
        dept_id="platform",
        is_admin=True,
        role_ids=[roles_map["admin_analyst"].role.id],
    )
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
    )
    app = create_app(runtime=runtime, settings=settings)
    return app, store


@pytest.mark.asyncio
async def test_super_admin_user_password_reset_and_role_crud() -> None:
    """Super-admin password reset revokes old sessions; system roles cannot be deleted."""
    app, _store = await _build_admin_app()
    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_c,
        httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as user_c,
    ):
        assert (
            await admin_c.post(
                "/api/v1/auth/login",
                json={"email": "admin@co.com", "password": _PW},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        created = await admin_c.post(
            "/api/v1/admin/users",
            json={
                "email": "bob@co.com",
                "display_name": "Bob",
                "password": _PW,
                "dept_id": "growth",
            },
            headers=CSRF_HEADERS,
        )
        assert created.status_code == 201
        bob_id = created.json()["id"]

        assert (
            await user_c.post(
                "/api/v1/auth/login",
                json={"email": "bob@co.com", "password": _PW},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200
        assert (await user_c.get("/api/v1/auth/me")).status_code == 200

        # Admin resets Bob's password -> existing cookie is immediately revoked (401).
        rst = await admin_c.post(
            f"/api/v1/admin/users/{bob_id}/reset-password",
            json={"new_password": "BrandNewPassword#99"},
            headers=CSRF_HEADERS,
        )
        assert rst.status_code == 200
        assert (await user_c.get("/api/v1/auth/me")).status_code == 401

        # Super-admin role CRUD + system role deletion protection.
        roles_list = (await admin_c.get("/api/v1/admin/roles")).json()
        sys_role = next(r for r in roles_list if r["is_system"])
        del_sys = await admin_c.delete(
            f"/api/v1/admin/roles/{sys_role['id']}", headers=CSRF_HEADERS
        )
        assert del_sys.status_code == 400
        assert del_sys.json()["detail"]["code"] == "SYSTEM_ROLE_PROTECTED"

        new_role = await admin_c.post(
            "/api/v1/admin/roles",
            json={
                "role_key": "realtime_ops",
                "display_name": "Realtime Ops",
                "table_grants": [
                    {
                        "table_fqn": "tianji_bi.ads_google_ads_realtime_daily",
                        "allowed_columns": ["stat_date", "cost_micros"],
                        "allow_all_rows": True,
                    }
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert new_role.status_code == 201
        rid = new_role.json()["id"]
        upd_role = await admin_c.put(
            f"/api/v1/admin/roles/{rid}",
            json={
                "display_name": "Realtime Ops V2",
                "description": "Updated",
                "table_grants": [],
            },
            headers=CSRF_HEADERS,
        )
        assert upd_role.status_code == 200
        assert upd_role.json()["display_name"] == "Realtime Ops V2"
        assert (
            await admin_c.delete(f"/api/v1/admin/roles/{rid}", headers=CSRF_HEADERS)
        ).status_code == 200


@pytest.mark.asyncio
async def test_llm_config_merge_encryption_and_router_hot_reload() -> None:
    """PG overrides env defaults, EMBED stays opt-in, and LlmRouter hot-reloads cleanly."""
    key = Fernet.generate_key().decode("ascii")
    cipher = CredentialCipher([key])
    repo = LlmConfigRepository(engine=None, cipher=cipher)  # type: ignore[arg-type]

    env = LlmSettings(
        base_url="https://env.example/v1",
        api_key=SecretStr("sk-env-secret-1234"),
        model="env-chat",
    )
    records: dict[LlmRoleSlot, LlmModelConfigRecord] = {
        "default": LlmModelConfigRecord(
            role_key="default",
            enabled=True,
            base_url="https://db.example/v1",
            encrypted_api_key=cipher.encrypt("sk-db-secret-9876"),
            model="db-chat",
        ),
        "embed": LlmModelConfigRecord(
            role_key="embed",
            enabled=True,
            base_url="https://jina.example/v1",
            encrypted_api_key=cipher.encrypt("jina_1234567890abcd"),
            model="jina-embeddings-v5-text-small",
        ),
    }
    effective = repo.merge_effective_settings(env, records)
    assert effective.resolve_role(ModelRole.REASONING).model == "db-chat"
    assert effective.resolve_role(ModelRole.REASONING).base_url == "https://db.example/v1"
    assert effective.is_embed_configured is True
    assert effective.resolve_role(ModelRole.EMBED).model == "jina-embeddings-v5-text-small"

    summaries = repo.build_summaries(env, records)
    default_sum = next(s for s in summaries if s.role_key == "default")
    assert default_sum.api_key_preview == mask_api_key_preview("sk-db-secret-9876")
    assert "sk-db-secret-9876" not in default_sum.model_dump_json()

    closed_clients: list[str] = []

    class _FakeCompletions:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def create(self, **kwargs: Any) -> Any:
            del kwargs
            return type(
                "Resp",
                (),
                {
                    "model": self.tag,
                    "choices": [
                        type(
                            "Choice",
                            (),
                            {
                                "finish_reason": "stop",
                                "message": type("Msg", (), {"content": "ok", "tool_calls": None})(),
                            },
                        )()
                    ],
                    "usage": type(
                        "Usage", (), {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
                    )(),
                },
            )()

    class _FakeClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.chat = type("Chat", (), {"completions": _FakeCompletions(tag)})()

        async def close(self) -> None:
            closed_clients.append(self.tag)

    router = LlmRouter(env, client_factory=lambda ep: _FakeClient(ep.model))
    first = await router.chat(ModelRole.REASONING, [{"role": "user", "content": "hi"}])
    assert first.model == "env-chat"
    await router.reload_settings(effective)
    assert closed_clients == ["env-chat"]
    assert router.is_embed_configured is True
    assert router.settings.resolve_role(ModelRole.REASONING).model == "db-chat"
    second = await router.chat(ModelRole.REASONING, [{"role": "user", "content": "hi"}])
    assert second.model == "db-chat"


def test_parse_semantic_bundle_payload_resolves_datasource_and_domain() -> None:
    """YAML parser resolves datasource names, attaches domain tags, and rejects bad YAML."""
    yaml_text = """
version: "1.0"
datasource: "doris_tianji_bi"
domain: "realtime"
tables:
  - table_fqn: "tianji_bi.ads_google_ads_realtime_daily"
    display_name: "实时日表"
    table_role: "fact"
    partition_column: "stat_date"
    columns:
      - column_name: "cost_micros"
        data_type: "bigint"
        logical_type: "numeric"
        additivity: "additive"
metrics:
  - name: "realtime_cost"
    display_name: "实时消耗"
    expression: "SUM(cost_micros)/1e6"
    additivity: "additive"
"""
    bundle, warnings = parse_semantic_bundle_payload(
        yaml_text,
        datasource_lookup={"doris_tianji_bi": ("ds-doris-1", "doris")},
    )
    assert warnings == []
    assert bundle.tables[0].datasource_id == "ds-doris-1"
    assert bundle.tables[0].dialect == "doris"
    assert bundle.tables[0].metadata_json["domain"] == "realtime"
    assert bundle.metrics[0].domain == "realtime"

    with pytest.raises(RecoverableToolError) as exc_info:
        parse_semantic_bundle_payload("tables: [invalid: {")
    assert exc_info.value.code == "INVALID_SEMANTIC_YAML"


def test_ocr_redteam_cross_role_rls_and_semantic_forbidden_columns() -> None:
    """Role union preserves semantic forbidden/PII and intersects fixed filters with user RLS."""
    now = datetime.now(UTC)
    user = UserRecord(
        id="u_mix",
        email="mix@co.com",
        display_name="Mix",
        dept_id="growth",
        requested_dept="finance",
        status="active",
        created_at=now,
        updated_at=now,
    )
    role_a = RoleRecord(
        id="r_plat",
        role_key="plat_ads",
        display_name="Plat",
        created_at=now,
        updated_at=now,
    )
    role_b = RoleRecord(
        id="r_sub",
        role_key="growth_sub",
        display_name="Sub",
        created_at=now,
        updated_at=now,
    )
    grants = [
        RoleTableGrantRecord(
            id="g_plat",
            role_id="r_plat",
            table_fqn="fact_ads",
            allowed_columns=("dt", "country", "spend", "secret_key"),
            required_rls_columns=("country",),
            fixed_row_filters=(RowFilter(column="channel", op="eq", values=("google",)),),
            allow_all_rows=False,
        ),
        RoleTableGrantRecord(
            id="g_sub",
            role_id="r_sub",
            table_fqn="fact_ads",
            allowed_columns=("dt", "phone"),
            allow_all_rows=False,
        ),
    ]
    scopes = [
        UserRlsScopeRecord(
            id="s1",
            user_id="u_mix",
            table_fqn="fact_ads",
            column_name="country",
            op="eq",
            values=("US",),
        ),
        UserRlsScopeRecord(
            id="s2",
            user_id="u_mix",
            table_fqn="fact_ads",
            column_name="channel",
            op="in",
            values=("google", "meta"),
        ),
    ]
    sem_policies = {
        "fact_ads": (frozenset({"secret_key"}), frozenset({"phone"})),
    }
    ctx = resolve_user_context(
        user,
        [role_a, role_b],
        grants,
        scopes,
        semantic_column_policies=sem_policies,
    )
    assert ctx.dept_id == "growth"
    tg = ctx.table_grants["fact_ads"]
    assert "secret_key" not in tg.allowed_columns
    assert "phone" in tg.pii_columns
    assert RowFilter(column="country", op="eq", values=("US",)) in tg.row_filters
    for rf in tg.row_filters:
        if rf.column == "channel":
            assert rf.values == ("google",)
