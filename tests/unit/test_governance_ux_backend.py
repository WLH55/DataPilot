"""L1 offline unit & API tests for model profile registry and draft-preview/commit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport
from pydantic import SecretStr

from datapilot.api.app import create_app
from datapilot.api.auth import LocalPasswordAuthProvider, hash_password
from datapilot.api.config import ApiSettings
from datapilot.api.deps import WorkbenchRuntime
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import CredentialCipher
from datapilot.db.datasources import DatasourceRecord
from datapilot.db.llm_configs import (
    LlmModelConfigInput,
    LlmModelConfigRecord,
    LlmModelProfileInput,
    LlmModelProfileRecord,
    LlmRoleSlot,
)
from datapilot.llm import LlmRouter, LlmSettings, ModelRole
from datapilot.semantic.drafter import DraftResult
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    SemanticBundle,
    TableCatalogEntry,
    ValueAnchor,
    compute_schema_fingerprint,
)
from tests.unit.fake_store import FakeWorkbenchStore

CSRF_HEADERS = {"X-Requested-With": "DataPilot", "Origin": "http://localhost:3000"}
_PW = "UxGovPass#2026"


class _InMemoryLlmConfigRepo:
    def __init__(self, cipher: CredentialCipher) -> None:
        self._cipher = cipher
        self.profiles: dict[str, LlmModelProfileRecord] = {}
        self.records: dict[LlmRoleSlot, LlmModelConfigRecord] = {}
        self._seq = 0

    async def list_profiles(self) -> dict[str, LlmModelProfileRecord]:
        return dict(self.profiles)

    async def get_profile(self, profile_id: str) -> LlmModelProfileRecord | None:
        return self.profiles.get(profile_id)

    async def create_profile(
        self, payload: LlmModelProfileInput, *, actor_id: str
    ) -> LlmModelProfileRecord:
        if any(p.name == payload.name for p in self.profiles.values()):
            raise FailClosedError("MODEL_PROFILE_NAME_EXISTS", "duplicate name")
        self._seq += 1
        pid = f"prof_{self._seq}"
        enc = (
            self._cipher.encrypt(payload.api_key.get_secret_value())
            if payload.api_key is not None
            else None
        )
        rec = LlmModelProfileRecord(
            id=pid,
            name=payload.name,
            model_type=payload.model_type,
            base_url=payload.base_url,
            encrypted_api_key=enc,
            model=payload.model,
            timeout_sec=payload.timeout_sec,
            max_retries=payload.max_retries,
            description=payload.description,
            created_by=actor_id,
            updated_by=actor_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        self.profiles[pid] = rec
        return rec

    async def update_profile(
        self, profile_id: str, payload: LlmModelProfileInput, *, actor_id: str
    ) -> LlmModelProfileRecord:
        prev = self.profiles.get(profile_id)
        if prev is None:
            raise RecoverableToolError("MODEL_PROFILE_NOT_FOUND", "not found")
        if payload.model_type != prev.model_type:
            for rk, rrec in self.records.items():
                if rrec.profile_id == profile_id:
                    req = "embedding" if rk == "embed" else "chat"
                    if req != payload.model_type:
                        raise RecoverableToolError("INVALID_MODEL_TYPE_FOR_ROLE", "type mismatch")
        enc = (
            None
            if payload.clear_api_key
            else (
                self._cipher.encrypt(payload.api_key.get_secret_value())
                if payload.api_key is not None
                else prev.encrypted_api_key
            )
        )
        updated = prev.model_copy(
            update={
                "name": payload.name,
                "model_type": payload.model_type,
                "base_url": payload.base_url,
                "encrypted_api_key": enc,
                "model": payload.model,
                "timeout_sec": payload.timeout_sec,
                "max_retries": payload.max_retries,
                "description": payload.description,
                "updated_by": actor_id,
            }
        )
        self.profiles[profile_id] = updated
        return updated

    async def delete_profile(self, profile_id: str) -> bool:
        bound = sorted(rk for rk, rec in self.records.items() if rec.profile_id == profile_id)
        if bound:
            raise FailClosedError(
                "MODEL_PROFILE_IN_USE",
                f"in use by {bound}",
                details={"bound_roles": bound},
            )
        return self.profiles.pop(profile_id, None) is not None

    async def list_records(self) -> dict[LlmRoleSlot, LlmModelConfigRecord]:
        return dict(self.records)

    async def save_slots(
        self, slots: list[LlmModelConfigInput], *, updated_by: str
    ) -> dict[LlmRoleSlot, LlmModelConfigRecord]:
        for item in slots:
            if item.profile_id is not None:
                prof = self.profiles.get(item.profile_id)
                if prof is None:
                    raise RecoverableToolError("MODEL_PROFILE_NOT_FOUND", "missing profile")
                req = "embedding" if item.role_key == "embed" else "chat"
                if prof.model_type != req:
                    raise RecoverableToolError("INVALID_MODEL_TYPE_FOR_ROLE", "type mismatch")
            prev = self.records.get(item.role_key)
            enc = (
                None
                if item.clear_api_key
                else (
                    self._cipher.encrypt(item.api_key.get_secret_value())
                    if item.api_key is not None
                    else (prev.encrypted_api_key if prev else None)
                )
            )
            self.records[item.role_key] = LlmModelConfigRecord(
                role_key=item.role_key,
                enabled=item.enabled,
                profile_id=item.profile_id,
                base_url=item.base_url,
                encrypted_api_key=enc,
                model=item.model,
                timeout_sec=item.timeout_sec,
                max_retries=item.max_retries,
                updated_by=updated_by,
            )
        return dict(self.records)

    def _real_helper(self) -> Any:
        from datapilot.db.llm_configs import LlmConfigRepository

        return LlmConfigRepository(engine=None, cipher=self._cipher)  # type: ignore[arg-type]

    def build_profile_summaries(
        self,
        profiles: dict[str, LlmModelProfileRecord],
        records: dict[LlmRoleSlot, LlmModelConfigRecord],
    ) -> list[Any]:
        return self._real_helper().build_profile_summaries(profiles, records)

    def merge_effective_settings(
        self,
        env_settings: LlmSettings,
        records: dict[LlmRoleSlot, LlmModelConfigRecord],
        profiles: dict[str, LlmModelProfileRecord] | None = None,
    ) -> LlmSettings:
        return self._real_helper().merge_effective_settings(env_settings, records, profiles)

    def build_summaries(
        self,
        env_settings: LlmSettings,
        records: dict[LlmRoleSlot, LlmModelConfigRecord],
        profiles: dict[str, LlmModelProfileRecord] | None = None,
    ) -> list[Any]:
        return self._real_helper().build_summaries(env_settings, records, profiles)


@pytest.mark.asyncio
async def test_model_profiles_crud_type_guard_and_in_use_delete_block() -> None:
    """Profile CRUD masks keys, blocks wrong role binding (422) and bound deletion (409)."""
    cipher = CredentialCipher([Fernet.generate_key().decode("ascii")])
    repo = _InMemoryLlmConfigRepo(cipher)
    env_llm = LlmSettings(
        base_url="https://env.example/v1",
        api_key=SecretStr("sk-env-fallback-key"),
        model="env-default-model",
    )
    router = LlmRouter(env_llm)
    probe_mock = AsyncMock(
        return_value={
            "ok": True,
            "role": "reasoning",
            "model": "deepseek-chat",
            "latency_ms": 12.5,
            "dimensions": None,
            "message": "ok",
        }
    )
    router.probe_role = probe_mock  # type: ignore[method-assign]

    store: Any = FakeWorkbenchStore()
    settings = ApiSettings(app_env="test", allowed_origins=("http://localhost:3000",))
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
        llm_config_repo=repo,  # type: ignore[arg-type]
        llm_router=router,
        env_llm_settings=env_llm,
        cipher=cipher,
    )
    app = create_app(runtime=runtime, settings=settings)

    await store.create_user(
        email="admin@co.com",
        display_name="Admin",
        password_hash=hash_password(_PW),
        is_admin=True,
        status="active",
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        await c.post(
            "/api/v1/auth/login",
            json={"email": "admin@co.com", "password": _PW},
            headers=CSRF_HEADERS,
        )

        # Create chat & embedding profiles
        chat_res = await c.post(
            "/api/v1/admin/models/profiles",
            json={
                "name": "DeepSeek-Main",
                "model_type": "chat",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "sk-secret-chat-12345678",
                "model": "deepseek-chat",
            },
            headers=CSRF_HEADERS,
        )
        assert chat_res.status_code == 201
        chat_prof = chat_res.json()
        assert "sk-secret-chat-12345678" not in chat_res.text
        assert chat_prof["has_api_key"] is True
        assert chat_prof["api_key_preview"] == "sk-s****5678"

        emb_res = await c.post(
            "/api/v1/admin/models/profiles",
            json={
                "name": "Jina-Embed",
                "model_type": "embedding",
                "base_url": "https://api.jina.ai/v1",
                "api_key": "jina_secret_987654321",
                "model": "jina-embeddings-v5-text-small",
            },
            headers=CSRF_HEADERS,
        )
        assert emb_res.status_code == 201
        emb_prof = emb_res.json()

        # Type mismatch: binding embedding profile to reasoning must fail with 422
        bad_bind = await c.put(
            "/api/v1/admin/models",
            json={
                "slots": [
                    {
                        "role_key": "reasoning",
                        "enabled": True,
                        "profile_id": emb_prof["id"],
                    }
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert bad_bind.status_code == 422
        assert bad_bind.json()["detail"]["code"] == "INVALID_MODEL_TYPE_FOR_ROLE"

        # Valid bindings hot-reload LlmRouter
        ok_bind = await c.put(
            "/api/v1/admin/models",
            json={
                "slots": [
                    {"role_key": "default", "enabled": True, "profile_id": chat_prof["id"]},
                    {"role_key": "embed", "enabled": True, "profile_id": emb_prof["id"]},
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert ok_bind.status_code == 200
        assert router.settings.resolve_role(ModelRole.REASONING).model == "deepseek-chat"
        assert router.settings.embed_model == "jina-embeddings-v5-text-small"

        # Deleting a bound profile fails with 409 MODEL_PROFILE_IN_USE
        del_blocked = await c.delete(
            f"/api/v1/admin/models/profiles/{chat_prof['id']}",
            headers=CSRF_HEADERS,
        )
        assert del_blocked.status_code == 409
        assert del_blocked.json()["detail"]["code"] == "MODEL_PROFILE_IN_USE"

        # Probe profile endpoint works cleanly
        probe_res = await c.post(
            f"/api/v1/admin/models/profiles/{chat_prof['id']}/test",
            headers=CSRF_HEADERS,
        )
        assert probe_res.status_code == 200
        assert probe_mock.await_count == 1

        # Unbind default then delete succeeds
        await c.put(
            "/api/v1/admin/models",
            json={"slots": [{"role_key": "default", "enabled": True, "profile_id": None}]},
            headers=CSRF_HEADERS,
        )
        assert router.settings.model == "env-default-model"
        del_ok = await c.delete(
            f"/api/v1/admin/models/profiles/{chat_prof['id']}",
            headers=CSRF_HEADERS,
        )
        assert del_ok.status_code == 200
    await router.aclose()


class _FakeDatasourceRepo:
    def __init__(self, rec: DatasourceRecord) -> None:
        self._rec = rec

    async def get_by_id(self, datasource_id: str) -> DatasourceRecord | None:
        return self._rec if datasource_id == self._rec.id else None


class _FakeSemanticStore:
    def __init__(self, existing: list[TableCatalogEntry]) -> None:
        self._existing = existing
        self.imported: list[SemanticBundle] = []
        self.drifted_commits: list[tuple[str, ...]] = []

    async def export_bundle(
        self, *, datasource_id: str | None = None, domain: str | None = None
    ) -> SemanticBundle:
        tbls = [
            t for t in self._existing if datasource_id is None or t.datasource_id == datasource_id
        ]
        return SemanticBundle(tables=tuple(tbls))

    async def import_bundle(self, bundle: SemanticBundle) -> dict[str, int]:
        self.imported.append(bundle)
        return {
            "tables": len(bundle.tables),
            "columns": sum(len(t.columns) for t in bundle.tables),
            "value_anchors": len(bundle.value_anchors),
        }

    async def commit_draft_bundle(
        self,
        bundle: SemanticBundle,
        *,
        drifted_table_fqns: tuple[str, ...] | list[str] = (),
    ) -> tuple[dict[str, int], list[dict[str, str]]]:
        counts = await self.import_bundle(bundle)
        self.drifted_commits.append(tuple(drifted_table_fqns))
        affected = [
            {
                "id": f"m_{fqn}",
                "name": f"roas_{fqn}",
                "display_name": f"ROAS ({fqn})",
                "table_fqn": fqn,
            }
            for fqn in drifted_table_fqns
        ]
        return counts, affected


@pytest.mark.asyncio
async def test_draft_preview_is_readonly_and_commit_persists_only_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """draft-preview performs zero writes and classifies new/unchanged/drifted accurately."""
    from datapilot.api import routes_semantic
    from datapilot.semantic.store import SemanticStore

    cipher = CredentialCipher([Fernet.generate_key().decode("ascii")])
    ds_rec = DatasourceRecord(
        id="ds_1",
        name="doris_test",
        dialect="doris",
        host="127.0.0.1",
        port=19030,
        username="root",
        encrypted_password=cipher.encrypt("pw"),
        database="tianji_bi",
    )

    col_date = ColumnCatalogEntry(column_name="stat_date", data_type="date")
    col_cost = ColumnCatalogEntry(column_name="cost", data_type="double")
    col_new = ColumnCatalogEntry(column_name="clicks", data_type="bigint")

    existing_unchanged = TableCatalogEntry(
        id="t_u",
        datasource_id="ds_1",
        dialect="doris",
        table_fqn="t_unchanged",
        columns=(col_date,),
        schema_fingerprint=compute_schema_fingerprint([("stat_date", "date")]),
        status="certified",
    )
    existing_drifted = TableCatalogEntry(
        id="t_d",
        datasource_id="ds_1",
        dialect="doris",
        table_fqn="t_drifted",
        display_name="原有中文名",
        columns=(col_date, col_cost),
        schema_fingerprint=compute_schema_fingerprint([("stat_date", "date"), ("cost", "double")]),
        status="certified",
    )
    fake_store = _FakeSemanticStore([existing_unchanged, existing_drifted])

    monkeypatch.setattr(
        routes_semantic,
        "_require_semantic_store",
        lambda _rt: fake_store,  # type: ignore[arg-type,return-value]
    )
    monkeypatch.setattr(routes_semantic, "build_adapter_for_record", lambda _r, _c: object())

    discovered = DraftResult(
        tables=(
            TableCatalogEntry(
                datasource_id="ds_1",
                dialect="doris",
                table_fqn="t_new",
                columns=(col_date, col_cost),
                schema_fingerprint=compute_schema_fingerprint(
                    [("stat_date", "date"), ("cost", "double")]
                ),
            ),
            TableCatalogEntry(
                datasource_id="ds_1",
                dialect="doris",
                table_fqn="t_unchanged",
                columns=(col_date,),
                schema_fingerprint=compute_schema_fingerprint([("stat_date", "date")]),
            ),
            TableCatalogEntry(
                datasource_id="ds_1",
                dialect="doris",
                table_fqn="t_drifted",
                columns=(col_date, col_new),
                schema_fingerprint=compute_schema_fingerprint(
                    [("stat_date", "date"), ("clicks", "bigint")]
                ),
            ),
        ),
        anchors=(
            ValueAnchor(table_fqn="t_new", column_name="country", raw_value="US"),
            ValueAnchor(table_fqn="t_unchanged", column_name="country", raw_value="DE"),
        ),
    )

    class _FakeDrafter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def draft_tables(self, _names: Any = None) -> DraftResult:
            return discovered

    monkeypatch.setattr(routes_semantic, "SemanticDrafter", _FakeDrafter)
    assert SemanticStore is not None

    store: Any = FakeWorkbenchStore()
    settings = ApiSettings(app_env="test", allowed_origins=("http://localhost:3000",))
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
        datasource_repo=_FakeDatasourceRepo(ds_rec),  # type: ignore[arg-type]
        cipher=cipher,
    )
    app = create_app(runtime=runtime, settings=settings)

    await store.create_user(
        email="admin@co.com",
        display_name="Admin",
        password_hash=hash_password(_PW),
        is_admin=True,
        status="active",
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        await c.post(
            "/api/v1/auth/login",
            json={"email": "admin@co.com", "password": _PW},
            headers=CSRF_HEADERS,
        )

        prev = await c.post(
            "/api/v1/admin/semantic/datasources/ds_1/draft-preview",
            json={},
            headers=CSRF_HEADERS,
        )
        assert prev.status_code == 200
        body = prev.json()
        assert fake_store.imported == []
        states = {item["table"]["table_fqn"]: item for item in body["tables"]}
        assert states["t_new"]["sync_state"] == "new"
        assert states["t_unchanged"]["sync_state"] == "unchanged"
        assert states["t_drifted"]["sync_state"] == "drifted"
        assert states["t_drifted"]["added_columns"] == ["clicks"]
        assert states["t_drifted"]["removed_columns"] == ["cost"]
        assert states["t_drifted"]["table"]["display_name"] == "原有中文名"

        # Commit ONLY t_new as certified; anchors for unselected t_unchanged must be dropped.
        commit = await c.post(
            "/api/v1/admin/semantic/datasources/ds_1/draft-commit",
            json={
                "tables": [states["t_new"]["table"]],
                "anchors": body["anchors"],
                "target_status": "certified",
                "rebuild_embeddings": False,
            },
            headers=CSRF_HEADERS,
        )
        assert commit.status_code == 200
        cbody = commit.json()
        assert cbody["tables_committed"] == 1
        assert cbody["value_anchors_upserted"] == 1
        assert len(fake_store.imported) == 1
        assert [t.table_fqn for t in fake_store.imported[0].tables] == ["t_new"]
        assert all(a.table_fqn == "t_new" for a in fake_store.imported[0].value_anchors)
        assert fake_store.imported[0].tables[0].status == "certified"

        # Commit drifted table -> drifted_tables=1 and affected_metrics returned.
        drift_commit = await c.post(
            "/api/v1/admin/semantic/datasources/ds_1/draft-commit",
            json={
                "tables": [states["t_drifted"]["table"]],
                "anchors": [],
                "target_status": "certified",
                "rebuild_embeddings": False,
            },
            headers=CSRF_HEADERS,
        )
        assert drift_commit.status_code == 200
        dbody = drift_commit.json()
        assert dbody["drifted_tables"] == 1
        assert fake_store.drifted_commits[-1] == ("t_drifted",)
        assert len(dbody["affected_metrics"]) == 1
        assert dbody["affected_metrics"][0]["table_fqn"] == "t_drifted"
        assert dbody["warnings"]
