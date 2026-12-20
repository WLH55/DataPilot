"""Offline unit tests for ApiSettings, scrypt auth, CSRF, RBAC/RLS, bootstrap, and FastAPI deps."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
import pytest
from fastapi import Depends, FastAPI
from pydantic import SecretStr, ValidationError
from starlette.requests import Request
from starlette.responses import Response

from datapilot.api.auth import (
    AuthProvider,
    LocalPasswordAuthProvider,
    clear_session_cookie,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_email,
    set_session_cookie,
    verify_csrf,
    verify_password,
)
from datapilot.api.bootstrap import (
    bootstrap_initial_admin,
    ensure_default_roles,
    seed_demo_accounts,
)
from datapilot.api.config import ApiSettings, normalize_origin
from datapilot.api.deps import (
    WorkbenchRuntime,
    get_authenticated_user,
    get_current_user_context,
    require_active_user,
    require_admin_user,
    require_csrf,
)
from datapilot.api.rbac import (
    RlsScopeInput,
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    resolve_user_context,
    summarize_table_grants,
)
from datapilot.core.errors import FailClosedError
from datapilot.core.security import RowFilter, UserContext
from tests.unit.fake_store import FakeWorkbenchStore


def _synthetic_input(tag: str) -> str:
    return f"unit-test-{tag}-phrase-2026"


def _make_request(
    method: str,
    *,
    headers: dict[str, str] | None = None,
    host: str = "127.0.0.1:8000",
    scheme: str = "http",
) -> Request:
    raw_headers = [(b"host", host.encode("latin-1"))]
    if headers:
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": "/api/v1/test",
        "raw_path": b"/api/v1/test",
        "query_string": b"",
        "headers": raw_headers,
    }
    return Request(scope)


def _make_user(
    *,
    user_id: str = "u1",
    email: str = "alice@example.com",
    dept_id: str = "growth",
    status: str = "active",
    is_admin: bool = False,
) -> UserRecord:
    now = datetime.now(UTC)
    return UserRecord(
        id=user_id,
        email=email,
        display_name="Alice",
        dept_id=dept_id,
        is_admin=is_admin,
        status=status,  # type: ignore[arg-type]
        created_at=now,
        updated_at=now,
    )


def _make_role(role_id: str, role_key: str) -> RoleRecord:
    now = datetime.now(UTC)
    return RoleRecord(
        id=role_id,
        role_key=role_key,
        display_name=role_key,
        created_at=now,
        updated_at=now,
    )


class TestApiSettings:
    def test_defaults_and_env_properties(self) -> None:
        dev_cfg = ApiSettings(app_env="dev")
        assert dev_cfg.cookie_secure is False
        assert dev_cfg.dev_mode_enabled is True
        assert dev_cfg.session_cookie_name == "dp_session"
        assert dev_cfg.max_snapshot_rows == 2000

        prod_cfg = ApiSettings(app_env="prod")
        assert prod_cfg.cookie_secure is True
        assert prod_cfg.dev_mode_enabled is False

        staging_cfg = ApiSettings(app_env="staging")
        assert staging_cfg.cookie_secure is True
        assert staging_cfg.dev_mode_enabled is False

    def test_allowed_origins_csv_and_json_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(
            "DATAPILOT_ALLOWED_ORIGINS",
            "HTTPS://App.Example.com:443/, http://localhost:3000/ , http://localhost:3000",
        )
        cfg = ApiSettings()
        assert cfg.allowed_origins == ("https://app.example.com", "http://localhost:3000")

        monkeypatch.setenv(
            "DATAPILOT_ALLOWED_ORIGINS",
            '["http://127.0.0.1:80/", "https://bi.example.com:8443"]',
        )
        cfg_json = ApiSettings()
        assert cfg_json.allowed_origins == ("http://127.0.0.1", "https://bi.example.com:8443")

    def test_invalid_origin_and_cookie_name_rejected(self) -> None:
        assert normalize_origin("javascript:alert(1)") is None
        assert normalize_origin("null") is None
        assert normalize_origin("http://example.com/path") is None
        with pytest.raises(ValidationError):
            ApiSettings(allowed_origins="ftp://bad.example.com")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ApiSettings(session_cookie_name="bad; cookie")

    def test_blank_bootstrap_credentials_normalize_to_none(self) -> None:
        cfg = ApiSettings(bootstrap_admin_email="   ", bootstrap_admin_password=SecretStr("   "))
        assert cfg.bootstrap_admin_email is None
        assert cfg.bootstrap_admin_password is None


class TestAuthPrimitivesAndCsrf:
    def test_normalize_email_valid_and_invalid(self) -> None:
        assert normalize_email("  Alice.Growth+1@DataPilot.Local ") == (
            "alice.growth+1@datapilot.local"
        )
        for bad in ("", "not-an-email", "a b@example.com", "a\nb@example.com", ".a@example.com"):
            with pytest.raises(ValueError):
                normalize_email(bad)

    def test_scrypt_hash_verify_and_dos_bounds(self) -> None:
        pw = _synthetic_input("alpha")
        digest_a = hash_password(pw)
        digest_b = hash_password(pw)
        assert digest_a != digest_b
        assert digest_a.startswith("scrypt$16384$8$1$")
        assert verify_password(pw, digest_a) is True
        assert verify_password(_synthetic_input("wrong"), digest_a) is False
        assert verify_password("x" * 200, digest_a) is False
        assert verify_password(pw, "scrypt$16384$8$1$nothex$nothex") is False
        assert verify_password(pw, "pbkdf2$100$1$1$aa$bb") is False
        assert verify_password(pw, "scrypt$1048576$64$1$00$00") is False

        with pytest.raises(ValueError):
            hash_password("short7!")
        with pytest.raises(ValueError):
            hash_password("a" * 129)

    def test_session_token_hashing_and_cookie_helpers(self) -> None:
        t1 = generate_session_token()
        t2 = generate_session_token()
        assert t1 != t2
        assert len(t1) >= 32
        h1 = hash_session_token(t1)
        assert len(h1) == 64
        assert h1 == hash_session_token(t1)
        with pytest.raises(ValueError):
            hash_session_token("   ")

        resp_dev = Response()
        set_session_cookie(resp_dev, t1, ApiSettings(app_env="dev"))
        dev_cookie = resp_dev.headers["set-cookie"]
        assert "dp_session=" in dev_cookie
        assert "HttpOnly" in dev_cookie
        assert "SameSite=lax" in dev_cookie
        assert "Secure" not in dev_cookie

        resp_prod = Response()
        set_session_cookie(resp_prod, t1, ApiSettings(app_env="prod"))
        prod_cookie = resp_prod.headers["set-cookie"]
        assert "HttpOnly" in prod_cookie
        assert "Secure" in prod_cookie

        resp_clear = Response()
        clear_session_cookie(resp_clear, ApiSettings(app_env="prod"))
        assert "Max-Age=0" in resp_clear.headers["set-cookie"]

    def test_verify_csrf_double_lock(self) -> None:
        settings = ApiSettings(app_env="dev")

        # Safe GET passes without CSRF header.
        verify_csrf(_make_request("GET"), settings)

        # Missing header on POST fails 403.
        with pytest.raises(Exception) as exc_missing:
            verify_csrf(_make_request("POST"), settings)
        assert getattr(exc_missing.value, "status_code", None) == 403
        assert getattr(exc_missing.value, "detail", {})["code"] == "CSRF_VALIDATION_FAILED"

        # Valid header + allowed origin passes.
        verify_csrf(
            _make_request(
                "POST",
                headers={"X-Requested-With": "DataPilot", "Origin": "http://localhost:3000"},
            ),
            settings,
        )

        # Valid header + self-host origin passes even if not in allowed_origins.
        verify_csrf(
            _make_request(
                "DELETE",
                host="bi.internal:9000",
                scheme="https",
                headers={"X-Requested-With": "DataPilot", "Origin": "https://bi.internal:9000"},
            ),
            settings,
        )

        # Foreign origin fails 403 even with valid custom header.
        with pytest.raises(Exception) as exc_foreign:
            verify_csrf(
                _make_request(
                    "PATCH",
                    headers={"X-Requested-With": "DataPilot", "Origin": "https://evil.example.com"},
                ),
                settings,
            )
        assert getattr(exc_foreign.value, "status_code", None) == 403

        # Null origin fails 403.
        with pytest.raises(Exception) as exc_null:
            verify_csrf(
                _make_request(
                    "PUT",
                    headers={"X-Requested-With": "DataPilot", "Origin": "null"},
                ),
                settings,
            )
        assert getattr(exc_null.value, "status_code", None) == 403

    async def test_local_password_auth_provider(self) -> None:
        store: Any = FakeWorkbenchStore()
        pw = _synthetic_input("login")
        user = await store.create_user(
            email="Alice@Example.com",
            display_name="Alice",
            password_hash=hash_password(pw),
            status="pending_approval",
        )
        provider = LocalPasswordAuthProvider(store)
        assert isinstance(provider, AuthProvider)

        identity = await provider.authenticate("  alice@example.com ", pw)
        assert identity is not None
        assert identity.user_id == user.id
        assert identity.status == "pending_approval"

        assert await provider.authenticate("alice@example.com", _synthetic_input("bad")) is None
        assert await provider.authenticate("missing@example.com", pw) is None
        assert await provider.authenticate("invalid-email", pw) is None


class TestRbacAndRlsResolution:
    def test_non_active_or_roleless_user_gets_empty_grants(self) -> None:
        role = _make_role("r1", "growth_analyst")
        grant = RoleTableGrantRecord(
            id="g1",
            role_id="r1",
            table_fqn="analytics.fact_ads",
            allowed_columns=("dt", "spend"),
            allow_all_rows=True,
        )
        for status in ("pending_approval", "rejected", "disabled"):
            user = _make_user(dept_id="", status=status)
            ctx = resolve_user_context(user, [role], [grant], [])
            assert ctx.table_grants == {}
            assert ctx.roles == frozenset()
            assert ctx.dept_id == "unassigned"

        active_no_roles = _make_user(status="active")
        ctx_no_roles = resolve_user_context(active_no_roles, [], [grant], [])
        assert ctx_no_roles.table_grants == {}

    def test_shared_role_with_user_level_rls_scopes(self) -> None:
        role = _make_role("r_growth", "growth_analyst")
        grant = RoleTableGrantRecord(
            id="g1",
            role_id="r_growth",
            table_fqn="fact_ads",
            allowed_columns=("dt", "country", "spend", "phone"),
            pii_columns=("phone",),
            required_rls_columns=("country",),
            allow_all_rows=False,
        )
        user_a = _make_user(user_id="user_a", email="a@example.com")
        user_b = _make_user(user_id="user_b", email="b@example.com")
        scopes = [
            UserRlsScopeRecord(
                id="s1",
                user_id="user_a",
                table_fqn="*",
                column_name="country",
                op="eq",
                values=("US",),
            ),
            UserRlsScopeRecord(
                id="s2",
                user_id="user_b",
                table_fqn="*",
                column_name="country",
                op="in",
                values=("UK", "DE"),
            ),
        ]

        ctx_a = resolve_user_context(user_a, [role], [grant], scopes)
        ctx_b = resolve_user_context(user_b, [role], [grant], scopes)
        assert ctx_a.table_grants["fact_ads"].allowed_columns == (
            ctx_b.table_grants["fact_ads"].allowed_columns
        )
        assert ctx_a.table_grants["fact_ads"].pii_columns == frozenset({"phone"})
        assert ctx_a.table_grants["fact_ads"].row_filters == (
            RowFilter(column="country", op="eq", values=("US",)),
        )
        assert ctx_b.table_grants["fact_ads"].row_filters == (
            RowFilter(column="country", op="in", values=("DE", "UK")),
        )

    def test_missing_required_rls_drops_table_fail_closed(self) -> None:
        role = _make_role("r_growth", "growth_analyst")
        grants = [
            RoleTableGrantRecord(
                id="g1",
                role_id="r_growth",
                table_fqn="fact_ads",
                allowed_columns=("dt", "country", "spend"),
                required_rls_columns=("country",),
                allow_all_rows=False,
            ),
            RoleTableGrantRecord(
                id="g2",
                role_id="r_growth",
                table_fqn="dim_channel",
                allowed_columns=("channel_id", "channel_name"),
                allow_all_rows=False,
            ),
        ]
        user = _make_user(user_id="user_no_scope")
        ctx = resolve_user_context(user, [role], grants, [])
        assert "fact_ads" not in ctx.table_grants
        assert "dim_channel" in ctx.table_grants

    def test_multi_role_pii_union_and_table_override_precedence(self) -> None:
        r1 = _make_role("r1", "role_a")
        r2 = _make_role("r2", "role_b")
        grants = [
            RoleTableGrantRecord(
                id="g1",
                role_id="r1",
                table_fqn="fact_orders",
                allowed_columns=("dt", "country", "phone", "amount"),
                pii_columns=("phone",),
                required_rls_columns=("country",),
                fixed_row_filters=(RowFilter(column="channel", op="eq", values=("google",)),),
            ),
            RoleTableGrantRecord(
                id="g2",
                role_id="r2",
                table_fqn="fact_orders",
                allowed_columns=("dt", "country", "phone", "revenue", "platform"),
                pii_columns=(),
                required_rls_columns=("country",),
            ),
        ]
        user = _make_user(user_id="u_multi")
        scopes = [
            UserRlsScopeRecord(
                id="s_wild",
                user_id="u_multi",
                table_fqn="*",
                column_name="country",
                op="eq",
                values=("US",),
            ),
            UserRlsScopeRecord(
                id="s_tbl",
                user_id="u_multi",
                table_fqn="fact_orders",
                column_name="country",
                op="in",
                values=("JP", "KR"),
            ),
            UserRlsScopeRecord(
                id="s_extra_allowed",
                user_id="u_multi",
                table_fqn="*",
                column_name="platform",
                op="eq",
                values=("ios",),
            ),
            UserRlsScopeRecord(
                id="s_extra_irrelevant",
                user_id="u_multi",
                table_fqn="*",
                column_name="nonexistent_col",
                op="eq",
                values=("x",),
            ),
        ]
        ctx = resolve_user_context(user, [r1, r2], grants, scopes)
        tbl_grant = ctx.table_grants["fact_orders"]
        assert tbl_grant.pii_columns == frozenset({"phone"})
        assert "revenue" in tbl_grant.allowed_columns
        assert tbl_grant.row_filters == (
            RowFilter(column="channel", op="eq", values=("google",)),
            RowFilter(column="country", op="in", values=("JP", "KR")),
            RowFilter(column="platform", op="eq", values=("ios",)),
        )
        summaries = summarize_table_grants(ctx)
        assert len(summaries) == 1
        assert summaries[0].table_fqn == "fact_orders"
        assert summaries[0].pii_columns == ("phone",)

    def test_user_allow_all_rows_scope_grants_full_table(self) -> None:
        role = _make_role("r1", "growth_analyst")
        grant = RoleTableGrantRecord(
            id="g1",
            role_id="r1",
            table_fqn="fact_ads",
            allowed_columns=("dt", "country", "spend"),
            required_rls_columns=("country",),
            allow_all_rows=False,
        )
        user = _make_user(user_id="u_exec")
        scope = UserRlsScopeRecord(
            id="s1",
            user_id="u_exec",
            table_fqn="*",
            column_name="*",
            allow_all_rows=True,
        )
        ctx = resolve_user_context(user, [role], [grant], [scope])
        assert ctx.table_grants["fact_ads"].row_filters == ()

    def test_invalid_table_override_fails_closed_and_scope_input_validates(self) -> None:
        role = _make_role("r1", "growth_analyst")
        grant = RoleTableGrantRecord(
            id="g1",
            role_id="r1",
            table_fqn="fact_ads",
            allowed_columns=("dt", "country", "spend"),
            required_rls_columns=("country",),
            allow_all_rows=False,
        )
        user = _make_user(user_id="u_bad_override")
        scopes = [
            UserRlsScopeRecord(
                id="s_wild",
                user_id="u_bad_override",
                table_fqn="*",
                column_name="country",
                op="eq",
                values=("US",),
            ),
            UserRlsScopeRecord(
                id="s_corrupt",
                user_id="u_bad_override",
                table_fqn="fact_ads",
                column_name="country",
                op="eq",
                values=(),
            ),
        ]
        ctx = resolve_user_context(user, [role], [grant], scopes)
        assert "fact_ads" not in ctx.table_grants

        with pytest.raises(ValidationError):
            RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=False)
        with pytest.raises(ValidationError):
            RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US", "UK"))
        with pytest.raises(ValidationError):
            RlsScopeInput(table_fqn="*", column_name="country", op="in", values=())


class TestBootstrapAndDemoSeeding:
    async def test_bootstrap_admin_and_default_roles_idempotent(self) -> None:
        store: Any = FakeWorkbenchStore()
        no_env = ApiSettings(app_env="dev")
        assert await bootstrap_initial_admin(store, no_env) is None

        roles = await ensure_default_roles(store)
        assert {"admin_analyst", "growth_analyst", "subscription_analyst", "viewer"} <= set(roles)

        admin_pw = _synthetic_input("admin-boot")
        settings = ApiSettings(
            app_env="dev",
            bootstrap_admin_email="admin@datapilot.local",
            bootstrap_admin_password=SecretStr(admin_pw),
        )
        admin1 = await bootstrap_initial_admin(store, settings)
        admin2 = await bootstrap_initial_admin(store, settings)
        assert admin1 is not None and admin2 is not None
        assert admin1.id == admin2.id
        assert admin1.is_admin is True
        assert admin1.status == "active"

        provider = LocalPasswordAuthProvider(store)
        auth_ok = await provider.authenticate("admin@datapilot.local", admin_pw)
        assert auth_ok is not None and auth_ok.is_admin is True

    async def test_seed_demo_accounts_dev_only_and_prod_blocked(self) -> None:
        store: Any = FakeWorkbenchStore()
        demo_pw = _synthetic_input("demo")

        for forbidden_env in ("staging", "prod"):
            with pytest.raises(FailClosedError) as exc_info:
                await seed_demo_accounts(
                    store,
                    ApiSettings(app_env=forbidden_env),  # type: ignore[arg-type]
                    demo_password=demo_pw,
                )
            assert exc_info.value.code == "DEMO_SEED_FORBIDDEN_IN_PROD"

        grants_by_role = {
            "growth_analyst": [
                RoleTableGrantRecord(
                    table_fqn="fact_ads",
                    allowed_columns=("dt", "country", "spend"),
                    required_rls_columns=("country",),
                )
            ],
            "admin_analyst": [
                RoleTableGrantRecord(
                    table_fqn="fact_ads",
                    allowed_columns=("dt", "country", "spend"),
                    allow_all_rows=True,
                )
            ],
        }
        hints = await seed_demo_accounts(
            store,
            ApiSettings(app_env="dev"),
            demo_password=demo_pw,
            table_grants_by_role=grants_by_role,
        )
        # Re-running is idempotent.
        hints_again = await seed_demo_accounts(
            store,
            ApiSettings(app_env="test"),
            demo_password=demo_pw,
            table_grants_by_role=grants_by_role,
        )
        assert len(hints) == 3
        assert len(hints_again) == 3
        for hint in hints:
            assert demo_pw not in hint.password_hint

        us_user = await store.get_user_by_email("growth_us@datapilot.local")
        assert us_user is not None
        us_ctx = await store.resolve_user_context_for_user(us_user)
        assert us_ctx.table_grants["fact_ads"].row_filters == (
            RowFilter(column="country", op="eq", values=("US",)),
        )


class TestFastApiDependencies:
    async def test_cookie_only_rbac_live_refresh_and_csrf_deps(self) -> None:
        settings = ApiSettings(app_env="test")
        store: Any = FakeWorkbenchStore()
        growth_role = await store.upsert_role(
            role_key="growth_analyst",
            display_name="Growth",
            table_grants=[
                RoleTableGrantRecord(
                    table_fqn="fact_ads",
                    allowed_columns=("dt", "country", "spend"),
                    required_rls_columns=("country",),
                )
            ],
        )
        pw = _synthetic_input("deps")
        pending_user = await store.create_user(
            email="pending@example.com",
            display_name="Pending",
            password_hash=hash_password(pw),
            status="pending_approval",
        )
        active_user = await store.create_user(
            email="analyst@example.com",
            display_name="Analyst",
            password_hash=hash_password(pw),
            dept_id="growth",
            status="active",
        )
        await store.set_user_roles(active_user.id, [growth_role.role.id])
        await store.set_user_rls_scopes(
            active_user.id,
            [RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",))],
        )
        admin_user = await store.create_user(
            email="admin@example.com",
            display_name="Admin",
            password_hash=hash_password(pw),
            dept_id="platform",
            is_admin=True,
            status="active",
        )

        pending_tok, _ = await store.create_session(pending_user.id)
        active_tok, _ = await store.create_session(active_user.id)
        admin_tok, _ = await store.create_session(admin_user.id)

        app = FastAPI()
        app.state.runtime = WorkbenchRuntime(
            settings=settings,
            store=store,
            auth_provider=LocalPasswordAuthProvider(store),
        )

        @app.get("/me")
        async def me_ep(
            user: Annotated[UserRecord, Depends(get_authenticated_user)],
        ) -> dict[str, str]:
            return {"id": user.id, "status": user.status}

        @app.get("/workbench")
        async def wb_ep(
            ctx: Annotated[UserContext, Depends(get_current_user_context)],
        ) -> dict[str, object]:
            return {
                "user_id": ctx.user_id,
                "tables": sorted(ctx.table_grants),
                "filters": [rf.model_dump() for rf in ctx.table_grants["fact_ads"].row_filters],
            }

        @app.get("/admin-only")
        async def admin_ep(
            user: Annotated[UserRecord, Depends(require_admin_user)],
        ) -> dict[str, str]:
            return {"admin_id": user.id}

        @app.post("/mutate", dependencies=[Depends(require_csrf)])
        async def mutate_ep(
            user: Annotated[UserRecord, Depends(require_active_user)],
        ) -> dict[str, str]:
            return {"ok": user.id}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Bearer header MUST NOT authenticate (cookie-only auth).
            res_bearer = await client.get("/me", headers={"Authorization": f"Bearer {active_tok}"})
            assert res_bearer.status_code == 401

            # Pending user can call /me, blocked on /workbench with 403 ACCOUNT_NOT_ACTIVE.
            res_pending_me = await client.get(
                "/me", headers={"Cookie": f"dp_session={pending_tok}"}
            )
            assert res_pending_me.status_code == 200
            assert res_pending_me.json()["status"] == "pending_approval"

            res_pending_wb = await client.get(
                "/workbench", headers={"Cookie": f"dp_session={pending_tok}"}
            )
            assert res_pending_wb.status_code == 403
            assert res_pending_wb.json()["detail"]["code"] == "ACCOUNT_NOT_ACTIVE"

            # Active non-admin gets live UserContext and is blocked from /admin-only.
            res_wb = await client.get("/workbench", headers={"Cookie": f"dp_session={active_tok}"})
            assert res_wb.status_code == 200
            assert res_wb.json()["filters"] == [{"column": "country", "op": "eq", "values": ["US"]}]

            res_non_admin = await client.get(
                "/admin-only", headers={"Cookie": f"dp_session={active_tok}"}
            )
            assert res_non_admin.status_code == 403
            assert res_non_admin.json()["detail"]["code"] == "ADMIN_REQUIRED"

            # Admin updates RLS scope -> immediately reflected on analyst's NEXT request!
            await store.set_user_rls_scopes(
                active_user.id,
                [RlsScopeInput(table_fqn="*", column_name="country", op="in", values=("DE", "UK"))],
            )
            res_wb_updated = await client.get(
                "/workbench", headers={"Cookie": f"dp_session={active_tok}"}
            )
            assert res_wb_updated.status_code == 200
            assert res_wb_updated.json()["filters"] == [
                {"column": "country", "op": "in", "values": ["DE", "UK"]}
            ]

            # Admin succeeds on /admin-only.
            res_admin = await client.get(
                "/admin-only", headers={"Cookie": f"dp_session={admin_tok}"}
            )
            assert res_admin.status_code == 200

            # Mutating route requires CSRF header.
            res_csrf_fail = await client.post(
                "/mutate", headers={"Cookie": f"dp_session={active_tok}"}
            )
            assert res_csrf_fail.status_code == 403
            assert res_csrf_fail.json()["detail"]["code"] == "CSRF_VALIDATION_FAILED"

            res_csrf_ok = await client.post(
                "/mutate",
                headers={
                    "Cookie": f"dp_session={active_tok}",
                    "X-Requested-With": "DataPilot",
                },
            )
            assert res_csrf_ok.status_code == 200

            # Disabling analyst immediately revokes access without waiting for cookie expiry.
            await store.update_user_status(active_user.id, status="disabled")
            res_revoked = await client.get(
                "/workbench", headers={"Cookie": f"dp_session={active_tok}"}
            )
            assert res_revoked.status_code in {401, 403}

        # Uninitialized app state returns 503 cleanly.
        uninit_app = FastAPI()

        @uninit_app.get("/me")
        async def uninit_me(
            user: Annotated[UserRecord, Depends(get_authenticated_user)],
        ) -> dict[str, str]:
            return {"id": user.id}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=uninit_app), base_url="http://testserver"
        ) as client:
            res_503 = await client.get("/me")
            assert res_503.status_code == 503
            assert res_503.json()["detail"]["code"] == "RUNTIME_NOT_INITIALIZED"
