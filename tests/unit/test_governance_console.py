"""L1 offline unit & security red-team tests for platform governance console (Change 1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from pydantic import SecretStr

from datapilot.api.app import create_app
from datapilot.api.auth import LocalPasswordAuthProvider
from datapilot.api.config import ApiSettings
from datapilot.api.deps import WorkbenchRuntime
from datapilot.api.rbac import (
    DepartmentTableGrantRecord,
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    enforce_department_table_ceiling,
    resolve_user_context,
)
from datapilot.api.store import WorkbenchStore
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import CredentialCipher, RowFilter
from datapilot.db.llm_configs import (
    LlmConfigRepository,
    LlmModelConfigRecord,
    LlmRoleSlot,
    mask_api_key_preview,
)
from datapilot.llm import LlmRouter, LlmSettings, ModelRole
from datapilot.semantic.store import parse_semantic_bundle_payload

CSRF_HEADERS = {"X-Requested-With": "DataPilot", "Origin": "http://localhost:3000"}
_PW = "GovernancePass#2026"


def _build_fresh_app() -> tuple[Any, WorkbenchStore]:
    settings = ApiSettings(app_env="test", allowed_origins=("http://localhost:3000",))
    store = WorkbenchStore()
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
    )
    app = create_app(runtime=runtime, settings=settings)
    return app, store


@pytest.mark.asyncio
async def test_cold_start_setup_atomic_concurrency_and_permanent_lock() -> None:
    """Only one concurrent /setup call may succeed; subsequent calls return 409 forever."""
    app, _store = _build_fresh_app()

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        st0 = await client.get("/api/v1/auth/setup-status")
        assert st0.status_code == 200
        assert st0.json() == {"needs_setup": True}

        r1, r2 = await asyncio.gather(
            client.post(
                "/api/v1/auth/setup",
                json={
                    "email": "boss1@company.com",
                    "display_name": "Boss One",
                    "password": _PW,
                    "initial_department_name": "Platform",
                },
                headers=CSRF_HEADERS,
            ),
            client.post(
                "/api/v1/auth/setup",
                json={
                    "email": "boss2@company.com",
                    "display_name": "Boss Two",
                    "password": _PW,
                },
                headers=CSRF_HEADERS,
            ),
        )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [201, 409]
        winner = r1 if r1.status_code == 201 else r2
        loser = r2 if r1.status_code == 201 else r1
        assert winner.json()["is_admin"] is True
        assert winner.json()["status"] == "active"
        assert loser.json()["detail"]["code"] == "SETUP_ALREADY_COMPLETED"

        st1 = await client.get("/api/v1/auth/setup-status")
        assert st1.json() == {"needs_setup": False}


@pytest.mark.asyncio
async def test_two_tier_departments_invitations_and_anti_escalation_red_team() -> None:
    """Self-created department owner can invite & manage roles ONLY inside super-admin ceilings."""
    app, store = _build_fresh_app()

    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_c,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as owner_c,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as member_c,
    ):
        # 1. Super-admin initializes platform.
        setup = await admin_c.post(
            "/api/v1/auth/setup",
            json={"email": "super@co.com", "display_name": "Super", "password": _PW},
            headers=CSRF_HEADERS,
        )
        assert setup.status_code == 201

        # 2. Regular user registers -> active immediately, zero table grants, creates a department.
        reg_owner = await owner_c.post(
            "/api/v1/auth/register",
            json={"email": "lead@co.com", "display_name": "Team Lead", "password": _PW},
            headers=CSRF_HEADERS,
        )
        assert reg_owner.status_code == 201
        assert reg_owner.json()["status"] == "active"
        assert reg_owner.json()["table_grants_summary"] == []

        dept_res = await owner_c.post(
            "/api/v1/departments",
            json={"display_name": "Growth Ads", "dept_key": "growth_ads"},
            headers=CSRF_HEADERS,
        )
        assert dept_res.status_code == 201
        dept_id = dept_res.json()["id"]

        # Department owner cannot access platform-only /api/v1/admin/* endpoints.
        assert (await owner_c.get("/api/v1/admin/users")).status_code == 403
        assert (await owner_c.get("/api/v1/admin/departments")).status_code == 403

        # 3. Department owner generates capped (max_uses=1) invite link.
        inv_res = await owner_c.post(
            f"/api/v1/departments/{dept_id}/invitations",
            json={"max_uses": 1, "expires_in_hours": 24},
            headers=CSRF_HEADERS,
        )
        assert inv_res.status_code == 201
        inv_code = inv_res.json()["code"]

        # Colleague registers with invite code -> atomically joins growth_ads.
        reg_mem = await member_c.post(
            "/api/v1/auth/register",
            json={
                "email": "analyst@co.com",
                "display_name": "Analyst",
                "password": _PW,
                "invite_code": inv_code,
            },
            headers=CSRF_HEADERS,
        )
        assert reg_mem.status_code == 201
        assert reg_mem.json()["dept_id"] == dept_id
        member_uid = reg_mem.json()["id"]

        # Exhausted invite code is rejected fail-closed.
        reg_exhausted = await member_c.post(
            "/api/v1/auth/register",
            json={
                "email": "late@co.com",
                "display_name": "Late",
                "password": _PW,
                "invite_code": inv_code,
            },
            headers=CSRF_HEADERS,
        )
        assert reg_exhausted.status_code == 400
        assert reg_exhausted.json()["detail"]["code"] == "INVALID_OR_EXPIRED_INVITATION"

        # 4. Red-team: dept owner attempts to create role before platform super-admin sets ceiling.
        escalate_res = await owner_c.post(
            f"/api/v1/departments/{dept_id}/roles",
            json={
                "role_key": "sneaky",
                "display_name": "Sneaky Role",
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
        assert escalate_res.status_code == 403
        assert escalate_res.json()["detail"]["code"] == "DEPARTMENT_CEILING_EXCEEDED"

        # 5. Super-admin assigns department table ceiling with forced PII column.
        ceil_res = await admin_c.put(
            f"/api/v1/admin/departments/{dept_id}/table-grants",
            json={
                "table_grants": [
                    {
                        "table_fqn": "tianji_bi.ads_google_ads_realtime_daily",
                        "allowed_columns": [
                            "stat_date",
                            "country_code",
                            "cost_micros",
                            "customer_name",
                        ],
                        "pii_columns": ["customer_name"],
                        "allow_all_columns": False,
                    }
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert ceil_res.status_code == 200

        # Trying to include disallowed column still fails closed.
        bad_col = await owner_c.post(
            f"/api/v1/departments/{dept_id}/roles",
            json={
                "role_key": "too_wide",
                "display_name": "Too Wide",
                "table_grants": [
                    {
                        "table_fqn": "tianji_bi.ads_google_ads_realtime_daily",
                        "allowed_columns": ["stat_date", "batch_id"],
                        "allow_all_rows": True,
                    }
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert bad_col.status_code == 403

        # Valid role within ceiling succeeds and inherits forced PII column.
        ok_role = await owner_c.post(
            f"/api/v1/departments/{dept_id}/roles",
            json={
                "role_key": "realtime_viewer",
                "display_name": "Realtime Viewer",
                "table_grants": [
                    {
                        "table_fqn": "tianji_bi.ads_google_ads_realtime_daily",
                        "allowed_columns": [
                            "stat_date",
                            "country_code",
                            "cost_micros",
                            "customer_name",
                        ],
                        "required_rls_columns": ["country_code"],
                        "allow_all_rows": False,
                    }
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert ok_role.status_code == 201
        role_id = ok_role.json()["id"]
        assert ok_role.json()["table_grants"][0]["pii_columns"] == ["customer_name"]

        # Assign role + US RLS scope to colleague -> immediate live effect.
        perm_res = await owner_c.put(
            f"/api/v1/departments/{dept_id}/members/{member_uid}/permissions",
            json={
                "role_ids": [role_id],
                "rls_scopes": [
                    {
                        "table_fqn": "tianji_bi.ads_google_ads_realtime_daily",
                        "column_name": "country_code",
                        "op": "eq",
                        "values": ["US"],
                        "allow_all_rows": False,
                    }
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert perm_res.status_code == 200

        me_mem = await member_c.get("/api/v1/auth/me")
        assert me_mem.status_code == 200
        grants = me_mem.json()["table_grants_summary"]
        assert len(grants) == 1
        assert grants[0]["table_fqn"] == "tianji_bi.ads_google_ads_realtime_daily"
        assert grants[0]["pii_columns"] == ["customer_name"]
        assert grants[0]["row_filters"][0]["values"] == ["US"]

        # 6. Super-admin revokes department table ceiling -> member loses access immediately!
        revoke_ceil = await admin_c.put(
            f"/api/v1/admin/departments/{dept_id}/table-grants",
            json={"table_grants": []},
            headers=CSRF_HEADERS,
        )
        assert revoke_ceil.status_code == 200
        me_after = await member_c.get("/api/v1/auth/me")
        assert me_after.json()["table_grants_summary"] == []

        # 7. Last owner cannot be removed.
        owner_id = reg_owner.json()["id"]
        rm_last = await owner_c.delete(
            f"/api/v1/departments/{dept_id}/members/{owner_id}",
            headers=CSRF_HEADERS,
        )
        assert rm_last.status_code == 400
        assert rm_last.json()["detail"]["code"] == "LAST_DEPARTMENT_OWNER"
        assert store is not None


@pytest.mark.asyncio
async def test_super_admin_user_password_reset_and_role_crud() -> None:
    """Super-admin password reset revokes old sessions; system roles cannot be deleted."""
    app, _store = _build_fresh_app()
    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_c,
        httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as user_c,
    ):
        await admin_c.post(
            "/api/v1/auth/setup",
            json={"email": "admin@co.com", "display_name": "Admin", "password": _PW},
            headers=CSRF_HEADERS,
        )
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

        # Bob logs in and accesses /me.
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


def test_rbac_department_ceiling_runtime_intersection_and_pii_union() -> None:
    """Unit check on resolve_user_context intersection and enforce_department_table_ceiling."""
    now = datetime.now(UTC)
    user = UserRecord(
        id="u1",
        email="u1@co.com",
        display_name="U1",
        dept_id="dept_a",
        status="active",
        created_at=now,
        updated_at=now,
    )
    role_a = RoleRecord(
        id="r_a",
        role_key="dept_a_analyst",
        display_name="Dept A",
        dept_id="dept_a",
        created_at=now,
        updated_at=now,
    )
    role_b = RoleRecord(
        id="r_b",
        role_key="dept_b_analyst",
        display_name="Dept B",
        dept_id="dept_b",
        created_at=now,
        updated_at=now,
    )
    grants = [
        RoleTableGrantRecord(
            id="g1",
            role_id="r_a",
            table_fqn="db.t1",
            allowed_columns=("dt", "cost", "secret_col"),
            pii_columns=(),
            allow_all_rows=True,
        ),
        RoleTableGrantRecord(
            id="g2",
            role_id="r_b",
            table_fqn="db.t2",
            allowed_columns=("dt", "cost"),
            allow_all_rows=True,
        ),
    ]
    ceilings = [
        DepartmentTableGrantRecord(
            dept_id="dept_a",
            table_fqn="db.t1",
            allowed_columns=("dt", "cost"),
            pii_columns=("cost",),
            allow_all_columns=False,
        )
    ]
    ctx = resolve_user_context(user, [role_a, role_b], grants, [], dept_ceilings=ceilings)
    assert set(ctx.table_grants.keys()) == {"db.t1"}
    assert ctx.table_grants["db.t1"].allowed_columns == frozenset({"dt", "cost"})
    assert ctx.table_grants["db.t1"].pii_columns == frozenset({"cost"})

    with pytest.raises(FailClosedError) as exc_info:
        enforce_department_table_ceiling(grants[:1], ceilings)
    assert exc_info.value.code == "DEPARTMENT_CEILING_EXCEEDED"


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


@pytest.mark.asyncio
async def test_invitation_expiry_and_revocation_guard() -> None:
    """Expired and revoked invitations fail closed without granting membership."""
    store = WorkbenchStore()
    now = datetime.now(UTC)
    owner = await store.create_user(
        email="owner@co.com",
        display_name="Owner",
        password_hash="scrypt$stub$hash",
        status="active",
        now=now,
    )
    other = await store.create_user(
        email="other@co.com",
        display_name="Other",
        password_hash="scrypt$stub$hash",
        status="active",
        now=now,
    )
    dept = await store.create_department(display_name="IAA", created_by=owner.id, now=now)
    inv_exp = await store.create_invitation(
        dept.id, created_by=owner.id, expires_in_hours=1, now=now
    )
    with pytest.raises(FailClosedError) as exc1:
        await store.join_department_by_code(other.id, inv_exp.code, now=now + timedelta(hours=2))
    assert exc1.value.code == "INVALID_OR_EXPIRED_INVITATION"

    inv_rev = await store.create_invitation(dept.id, created_by=owner.id, now=now)
    await store.revoke_invitation(dept.id, inv_rev.id, now=now)
    with pytest.raises(FailClosedError) as exc2:
        await store.join_department_by_code(other.id, inv_rev.code, now=now)
    assert exc2.value.code == "INVALID_OR_EXPIRED_INVITATION"
    assert await store.get_department_membership(dept.id, other.id) is None
    assert UserRlsScopeRecord is not None


@pytest.mark.asyncio
async def test_ocr_redteam_rls_self_bypass_owner_takeover_and_setup_lockout() -> None:
    """Verify Critical/High OCR fixes: RLS bypass, owner takeover, setup lock, dept spoofing."""
    app, store = _build_fresh_app()
    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_client,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as alice_client,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as bob_client,
    ):
        # 1. Cold-start lockout guard: /register fails closed before /setup creates super-admin.
        pre_reg = await alice_client.post(
            "/api/v1/auth/register",
            json={"email": "early@co.com", "display_name": "Early", "password": _PW},
            headers=CSRF_HEADERS,
        )
        assert pre_reg.status_code == 403
        assert pre_reg.json()["detail"]["code"] == "SETUP_REQUIRED"

        # Complete /setup.
        setup = await admin_client.post(
            "/api/v1/auth/setup",
            json={"email": "root@co.com", "display_name": "Root", "password": _PW},
            headers=CSRF_HEADERS,
        )
        assert setup.status_code == 201

        # 2. Register Alice with spoofed requested_dept -> UserContext.dept_id stays unassigned.
        reg_alice = await alice_client.post(
            "/api/v1/auth/register",
            json={
                "email": "alice@co.com",
                "display_name": "Alice",
                "password": _PW,
                "requested_dept": "finance",
            },
            headers=CSRF_HEADERS,
        )
        assert reg_alice.status_code == 201
        alice_id = reg_alice.json()["id"]
        alice_ctx = await store.resolve_user_context_for_user(alice_id)
        assert alice_ctx.dept_id == "unassigned"

        # 3. Critical #1: Self-created dept cannot grant self allow_all_rows / wildcard RLS.
        own_dept = (
            await alice_client.post(
                "/api/v1/departments",
                json={"display_name": "Dummy", "dept_key": "dummy"},
                headers=CSRF_HEADERS,
            )
        ).json()
        self_bypass = await alice_client.put(
            f"/api/v1/departments/{own_dept['id']}/members/{alice_id}/permissions",
            json={"rls_scopes": [{"table_fqn": "*", "column_name": "*", "allow_all_rows": True}]},
            headers=CSRF_HEADERS,
        )
        assert self_bypass.status_code == 403
        assert self_bypass.json()["detail"]["code"] == "DEPARTMENT_SCOPE_FORBIDDEN"

        # Invite Bob into Dummy as department `admin` -> High #4: Bob cannot self-promote to `owner`
        # nor demote/remove Alice (owner), nor grant wildcard/allow_all_rows RLS to anyone.
        inv = (
            await alice_client.post(
                f"/api/v1/departments/{own_dept['id']}/invitations",
                json={"max_uses": 5},
                headers=CSRF_HEADERS,
            )
        ).json()
        reg_bob = await bob_client.post(
            "/api/v1/auth/register",
            json={
                "email": "bob@co.com",
                "display_name": "Bob",
                "password": _PW,
                "invite_code": inv["code"],
            },
            headers=CSRF_HEADERS,
        )
        assert reg_bob.status_code == 201
        bob_id = reg_bob.json()["id"]
        assert (
            await alice_client.patch(
                f"/api/v1/departments/{own_dept['id']}/members/{bob_id}",
                json={"member_role": "admin"},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        # Bob tries to promote himself to owner -> 403 DEPARTMENT_OWNER_REQUIRED.
        takeover_self = await bob_client.patch(
            f"/api/v1/departments/{own_dept['id']}/members/{bob_id}",
            json={"member_role": "owner"},
            headers=CSRF_HEADERS,
        )
        assert takeover_self.status_code == 403
        assert takeover_self.json()["detail"]["code"] == "DEPARTMENT_OWNER_REQUIRED"

        # Bob tries to remove Alice (owner) -> 403 DEPARTMENT_OWNER_REQUIRED.
        evict_owner = await bob_client.delete(
            f"/api/v1/departments/{own_dept['id']}/members/{alice_id}",
            headers=CSRF_HEADERS,
        )
        assert evict_owner.status_code == 403
        assert evict_owner.json()["detail"]["code"] == "DEPARTMENT_OWNER_REQUIRED"

        # Bob tries to set wildcard RLS on Alice -> 403 DEPARTMENT_SCOPE_FORBIDDEN.
        wild_rls = await bob_client.put(
            f"/api/v1/departments/{own_dept['id']}/members/{alice_id}/permissions",
            json={
                "rls_scopes": [
                    {"table_fqn": "*", "column_name": "country", "op": "eq", "values": ["US"]}
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert wild_rls.status_code == 403


def test_ocr_redteam_cross_role_rls_and_semantic_forbidden_columns() -> None:
    """High #2 & #3: Dept role cannot relax platform RLS; semantic forbidden/PII always enforced."""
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
    platform_role = RoleRecord(
        id="r_plat",
        role_key="plat_ads",
        display_name="Plat",
        dept_id=None,
        created_at=now,
        updated_at=now,
    )
    dept_role = RoleRecord(
        id="r_dept",
        role_key="growth_sub",
        display_name="Dept",
        dept_id="growth",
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
            id="g_dept",
            role_id="r_dept",
            table_fqn="fact_ads",
            allowed_columns=("dt", "phone"),
            allow_all_rows=True,  # Attempts to relax platform RLS!
        ),
    ]
    ceilings = [
        DepartmentTableGrantRecord(
            dept_id="growth",
            table_fqn="fact_ads",
            allow_all_columns=True,
        )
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
            values=("google", "meta"),  # Attempts to widen fixed filter 'google'!
        ),
    ]
    sem_policies = {
        "fact_ads": (frozenset({"secret_key"}), frozenset({"phone"})),
    }
    ctx = resolve_user_context(
        user,
        [platform_role, dept_role],
        grants,
        scopes,
        dept_ceilings=ceilings,
        semantic_column_policies=sem_policies,
    )
    assert ctx.dept_id == "growth"
    tg = ctx.table_grants["fact_ads"]
    # High #3: semantic forbidden column stripped and semantic PII column added!
    assert "secret_key" not in tg.allowed_columns
    assert "phone" in tg.pii_columns
    # High #2: platform RLS preserved & fixed filter intersected (never widened to 'meta')!
    assert RowFilter(column="country", op="eq", values=("US",)) in tg.row_filters
    assert (
        RowFilter(column="channel", op="in", values=("google",)) in tg.row_filters
        or RowFilter(column="channel", op="eq", values=("google",)) in tg.row_filters
    )
    for rf in tg.row_filters:
        if rf.column == "channel":
            assert rf.values == ("google",)
