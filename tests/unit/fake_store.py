"""Lightweight in-memory FakeWorkbenchStore for offline L1 unit tests only."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from datapilot.api.auth import generate_session_token, hash_session_token, normalize_email
from datapilot.api.auth_store import (
    UserSessionRecord,
    now_utc,
    strip_required,
    validate_pagination,
)
from datapilot.api.chat_store import (
    ChatSessionRecord,
    ChatTurnRecord,
    ObjectRowsPayload,
    SemanticTableAssetSummary,
    build_object_rows_from_parquet,
)
from datapilot.api.rbac import (
    RlsScopeInput,
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    UserStatus,
    resolve_user_context,
)
from datapilot.api.rbac_store import RoleWithGrants, check_unique_scopes
from datapilot.core.contracts import DataObjectMeta
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import UserContext
from datapilot.data.storage import ParquetStore
from datapilot.memory.lineage import LineageManager
from datapilot.memory.models import LineageRecord, LineageStatus, ensure_aware_datetime
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord

_UNSET: Any = object()


class FakeWorkbenchStore:
    """Offline test double implementing the WorkbenchStore async interface in memory."""

    def __init__(
        self,
        *,
        parquet_store: ParquetStore | None = None,
        lineage_manager: LineageManager | None = None,
    ) -> None:
        self._engine: Any = None
        self._parquet_store = parquet_store
        self._lineage_manager = lineage_manager
        self._users: dict[str, UserRecord] = {}
        self._user_passwords: dict[str, str] = {}
        self._user_id_by_email: dict[str, str] = {}
        self._sessions: dict[str, UserSessionRecord] = {}
        self._roles: dict[str, RoleRecord] = {}
        self._role_id_by_key: dict[str, str] = {}
        self._role_grants: dict[str, list[RoleTableGrantRecord]] = {}
        self._user_roles: dict[str, list[str]] = {}
        self._user_scopes: dict[str, list[UserRlsScopeRecord]] = {}
        self._chat_sessions: dict[str, ChatSessionRecord] = {}
        self._chat_turns: dict[str, ChatTurnRecord] = {}
        self._data_objects: dict[str, LineageRecord] = {}
        self._sql_audit_logs: list[SqlAuditRecord] = []
        self._audit_traces: list[AuditTraceRecord] = []
        self._semantic_tables: list[SemanticTableAssetSummary] = []

    @property
    def engine(self) -> Any:
        return self._engine

    async def has_any_users(self) -> bool:
        return bool(self._users)

    async def reset_user_password(
        self, user_id: str, password_hash: str, *, now: datetime | None = None
    ) -> UserRecord:
        uid = strip_required(user_id, "user_id")
        pw = strip_required(password_hash, "password_hash")
        ref_now = now_utc(now)
        existing = self._users.get(uid)
        if existing is None:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        self._user_passwords[uid] = pw
        updated = existing.model_copy(update={"updated_at": ref_now})
        self._users[uid] = updated
        await self.revoke_user_sessions(uid, now=ref_now)
        return updated

    async def create_user(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        requested_dept: str = "",
        apply_reason: str = "",
        is_admin: bool = False,
        status: UserStatus = "active",
        approved_by: str | None = None,
        approved_at: datetime | None = None,
        user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_email = normalize_email(email)
        if clean_email in self._user_id_by_email:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            )
        ref_now = now_utc(now)
        uid = user_id.strip() if user_id and user_id.strip() else str(uuid.uuid4())
        record = UserRecord(
            id=uid,
            email=clean_email,
            display_name=strip_required(display_name, "display_name"),
            dept_id=dept_id.strip(),
            requested_dept=requested_dept.strip(),
            apply_reason=apply_reason.strip(),
            is_admin=is_admin,
            status=status,
            approved_by=approved_by.strip() if approved_by and approved_by.strip() else None,
            approved_at=ensure_aware_datetime(approved_at) if approved_at is not None else None,
            created_at=ref_now,
            updated_at=ref_now,
        )
        self._users[uid] = record
        self._user_passwords[uid] = strip_required(password_hash, "password_hash")
        self._user_id_by_email[clean_email] = uid
        return record

    async def get_user_by_id(self, user_id: str) -> UserRecord | None:
        return self._users.get(strip_required(user_id, "user_id"))

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        try:
            clean = normalize_email(email)
        except ValueError:
            return None
        uid = self._user_id_by_email.get(clean)
        return self._users.get(uid) if uid is not None else None

    async def get_user_credentials_by_email(self, email: str) -> tuple[UserRecord, str] | None:
        try:
            clean = normalize_email(email)
        except ValueError:
            return None
        uid = self._user_id_by_email.get(clean)
        if uid is None:
            return None
        return self._users[uid], self._user_passwords[uid]

    async def list_users(
        self,
        *,
        status: UserStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[UserRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        items = list(self._users.values())
        if status is not None:
            items = [u for u in items if u.status == status]
        needle = search.strip().lower() if search and search.strip() else None
        if needle is not None:
            items = [
                u
                for u in items
                if needle in u.email.lower()
                or needle in u.display_name.lower()
                or needle in u.dept_id.lower()
                or needle in u.requested_dept.lower()
            ]
        items.sort(key=lambda u: (-u.created_at.timestamp(), u.id))
        return items[offset : offset + limit], len(items)

    def _replace_roles(self, user_id: str, role_ids: Sequence[str]) -> None:
        unique_ids = list(dict.fromkeys(rid.strip() for rid in role_ids if rid.strip()))
        missing = [rid for rid in unique_ids if rid not in self._roles]
        if missing:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Unknown role IDs: {missing}")
        self._user_roles[user_id] = unique_ids

    def _replace_scopes(
        self, user_id: str, scopes: Sequence[RlsScopeInput], ref_now: datetime
    ) -> None:
        check_unique_scopes(scopes)
        self._user_scopes[user_id] = [
            UserRlsScopeRecord(
                id=str(uuid.uuid4()),
                user_id=user_id,
                table_fqn=s.table_fqn,
                column_name=s.column_name,
                op=s.op,
                values=s.values,
                allow_all_rows=s.allow_all_rows,
                created_at=ref_now,
                updated_at=ref_now,
            )
            for s in scopes
        ]

    async def update_user_permissions(
        self,
        user_id: str,
        *,
        dept_id: str | None = None,
        role_ids: Sequence[str] | None = None,
        rls_scopes: Sequence[RlsScopeInput] | None = None,
        is_admin: bool | None = None,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        uid = strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == uid and is_admin is False:
            raise FailClosedError(
                "CANNOT_REMOVE_OWN_ADMIN",
                "Administrators cannot revoke their own admin privileges.",
            )
        existing = self._users.get(uid)
        if existing is None:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        ref_now = now_utc(now)
        if role_ids is not None:
            self._replace_roles(uid, role_ids)
        if rls_scopes is not None:
            self._replace_scopes(uid, rls_scopes, ref_now)
        updated = existing.model_copy(
            update={
                "dept_id": existing.dept_id if dept_id is None else dept_id.strip(),
                "is_admin": existing.is_admin if is_admin is None else is_admin,
                "updated_at": ref_now,
            }
        )
        self._users[uid] = updated
        return updated

    async def update_user_status(
        self,
        user_id: str,
        *,
        status: UserStatus,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        uid = strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == uid and status != "active":
            raise FailClosedError(
                "CANNOT_DISABLE_SELF",
                "Administrators cannot disable or reject their own active account.",
            )
        existing = self._users.get(uid)
        if existing is None:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        ref_now = now_utc(now)
        updated = existing.model_copy(update={"status": status, "updated_at": ref_now})
        self._users[uid] = updated
        if status in {"disabled", "rejected"}:
            await self.revoke_user_sessions(uid, now=ref_now)
        return updated

    async def create_session(
        self,
        user_id: str,
        *,
        ttl_hours: int = 168,
        user_agent: str = "",
        ip_addr: str = "",
        now: datetime | None = None,
    ) -> tuple[str, UserSessionRecord]:
        uid = strip_required(user_id, "user_id")
        if uid not in self._users:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        ref_now = now_utc(now)
        raw_token = generate_session_token()
        token_hash = hash_session_token(raw_token)
        rec = UserSessionRecord(
            token_hash=token_hash,
            user_id=uid,
            expires_at=ref_now + timedelta(hours=ttl_hours),
            revoked_at=None,
            last_seen_at=ref_now,
            user_agent=user_agent[:512],
            ip_addr=ip_addr[:128],
            created_at=ref_now,
        )
        self._sessions[token_hash] = rec
        return raw_token, rec

    async def get_session_user(
        self, raw_token: str, *, now: datetime | None = None, touch: bool = True
    ) -> tuple[UserRecord, UserSessionRecord] | None:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return None
        ref_now = now_utc(now)
        sess = self._sessions.get(token_hash)
        if sess is None or sess.revoked_at is not None or sess.expires_at <= ref_now:
            return None
        user = self._users.get(sess.user_id)
        if user is None:
            return None
        if touch:
            sess = sess.model_copy(update={"last_seen_at": ref_now})
            self._sessions[token_hash] = sess
        return user, sess

    async def revoke_session(self, raw_token: str, *, now: datetime | None = None) -> bool:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return False
        sess = self._sessions.get(token_hash)
        if sess is None or sess.revoked_at is not None:
            return False
        self._sessions[token_hash] = sess.model_copy(update={"revoked_at": now_utc(now)})
        return True

    async def revoke_user_sessions(self, user_id: str, *, now: datetime | None = None) -> int:
        uid = strip_required(user_id, "user_id")
        ref_now = now_utc(now)
        count = 0
        for token_hash, sess in list(self._sessions.items()):
            if sess.user_id == uid and sess.revoked_at is None:
                self._sessions[token_hash] = sess.model_copy(update={"revoked_at": ref_now})
                count += 1
        return count

    async def upsert_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        role_id: str | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        clean_key = strip_required(role_key, "role_key").lower()
        clean_name = strip_required(display_name, "display_name")
        ref_now = now_utc(now)
        existing_id = self._role_id_by_key.get(clean_key)
        rid = (
            existing_id
            if existing_id is not None
            else (role_id.strip() if role_id and role_id.strip() else str(uuid.uuid4()))
        )
        existing_role = self._roles.get(rid)
        role_rec = RoleRecord(
            id=rid,
            role_key=clean_key,
            display_name=clean_name,
            description=description.strip(),
            is_system=is_system,
            created_at=existing_role.created_at if existing_role is not None else ref_now,
            updated_at=ref_now,
        )
        self._roles[rid] = role_rec
        self._role_id_by_key[clean_key] = rid
        if table_grants is not None:
            deduped = {g.table_fqn: g for g in table_grants}
            self._role_grants[rid] = [
                deduped[k].model_copy(
                    update={
                        "id": deduped[k].id or str(uuid.uuid4()),
                        "role_id": rid,
                        "created_at": deduped[k].created_at or ref_now,
                        "updated_at": ref_now,
                    }
                )
                for k in sorted(deduped)
            ]
        return RoleWithGrants(role=role_rec, table_grants=tuple(self._role_grants.get(rid, ())))

    async def create_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        clean_key = strip_required(role_key, "role_key").lower()
        if clean_key in self._role_id_by_key:
            raise FailClosedError("ROLE_KEY_EXISTS", f"Role key '{clean_key}' already exists.")
        return await self.upsert_role(
            role_key=clean_key,
            display_name=display_name,
            description=description,
            is_system=is_system,
            table_grants=table_grants,
            now=now,
        )

    async def create_user_with_access(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        is_admin: bool = False,
        approved_by: str = "",
        role_ids: Sequence[str] = (),
        rls_scopes: Sequence[RlsScopeInput] = (),
        now: datetime | None = None,
    ) -> UserRecord:
        clean_email = normalize_email(email)
        if clean_email in self._user_id_by_email:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            )
        for rid in role_ids:
            if rid not in self._roles:
                raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{rid}' does not exist.")
        check_unique_scopes(rls_scopes)
        ref_now = now_utc(now)
        created = await self.create_user(
            email=clean_email,
            display_name=display_name,
            password_hash=password_hash,
            dept_id=dept_id.strip().lower(),
            requested_dept=dept_id.strip().lower(),
            is_admin=is_admin,
            status="active",
            approved_by=approved_by,
            approved_at=ref_now,
            now=ref_now,
        )
        if role_ids:
            await self.set_user_roles(created.id, role_ids, now=ref_now)
        if rls_scopes:
            await self.set_user_rls_scopes(created.id, rls_scopes, now=ref_now)
        return created

    async def update_role_by_id(
        self,
        role_id: str,
        *,
        display_name: str,
        description: str = "",
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        existing = await self.get_role_by_id(role_id)
        if existing is None:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
        return await self.upsert_role(
            role_key=existing.role.role_key,
            display_name=display_name,
            description=description,
            is_system=existing.role.is_system,
            table_grants=table_grants,
            role_id=existing.role.id,
            now=now,
        )

    async def delete_role(self, role_id: str) -> None:
        existing = await self.get_role_by_id(role_id)
        if existing is None:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
        if existing.role.is_system:
            raise FailClosedError(
                "SYSTEM_ROLE_PROTECTED",
                f"System role '{existing.role.role_key}' cannot be deleted.",
            )
        self._roles.pop(existing.role.id, None)
        self._role_id_by_key.pop(existing.role.role_key, None)
        self._role_grants.pop(existing.role.id, None)
        for uid, rids in list(self._user_roles.items()):
            self._user_roles[uid] = [rid for rid in rids if rid != existing.role.id]

    async def get_role_by_key(self, role_key: str) -> RoleWithGrants | None:
        rid = self._role_id_by_key.get(strip_required(role_key, "role_key").lower())
        if rid is None:
            return None
        return RoleWithGrants(
            role=self._roles[rid], table_grants=tuple(self._role_grants.get(rid, ()))
        )

    async def get_role_by_id(self, role_id: str) -> RoleWithGrants | None:
        rid = strip_required(role_id, "role_id")
        role_rec = self._roles.get(rid)
        if role_rec is None:
            return None
        return RoleWithGrants(role=role_rec, table_grants=tuple(self._role_grants.get(rid, ())))

    async def list_roles(self) -> list[RoleWithGrants]:
        ordered = sorted(self._roles.values(), key=lambda r: r.role_key)
        return [
            RoleWithGrants(role=r, table_grants=tuple(self._role_grants.get(r.id, ())))
            for r in ordered
        ]

    async def get_user_roles(self, user_id: str) -> list[RoleRecord]:
        rids = self._user_roles.get(strip_required(user_id, "user_id"), ())
        return sorted(
            (self._roles[rid] for rid in rids if rid in self._roles), key=lambda r: r.role_key
        )

    async def get_user_rls_scopes(self, user_id: str) -> list[UserRlsScopeRecord]:
        scopes = list(self._user_scopes.get(strip_required(user_id, "user_id"), ()))
        return sorted(scopes, key=lambda s: (s.table_fqn, s.column_name))

    async def get_users_access_batch(
        self, user_ids: Sequence[str]
    ) -> tuple[dict[str, list[RoleRecord]], dict[str, list[UserRlsScopeRecord]]]:
        roles_by_user: dict[str, list[RoleRecord]] = {}
        scopes_by_user: dict[str, list[UserRlsScopeRecord]] = {}
        for uid in user_ids:
            clean = uid.strip()
            if not clean:
                continue
            roles_by_user[clean] = await self.get_user_roles(clean)
            scopes_by_user[clean] = await self.get_user_rls_scopes(clean)
        return roles_by_user, scopes_by_user

    async def set_user_roles(
        self, user_id: str, role_ids: Sequence[str], *, now: datetime | None = None
    ) -> list[RoleRecord]:
        _ = now
        uid = strip_required(user_id, "user_id")
        if uid not in self._users:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        self._replace_roles(uid, role_ids)
        return await self.get_user_roles(uid)

    async def set_user_rls_scopes(
        self, user_id: str, scopes: Sequence[RlsScopeInput], *, now: datetime | None = None
    ) -> list[UserRlsScopeRecord]:
        uid = strip_required(user_id, "user_id")
        if uid not in self._users:
            raise RecoverableToolError("USER_NOT_FOUND", f"User '{uid}' does not exist.")
        self._replace_scopes(uid, scopes, now_utc(now))
        return await self.get_user_rls_scopes(uid)

    async def get_semantic_column_policies(
        self, table_fqns: Collection[str]
    ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        _ = table_fqns
        return {}

    async def get_user_access_bundle(
        self, user_or_id: UserRecord | str
    ) -> tuple[UserRecord, list[RoleRecord], list[UserRlsScopeRecord], UserContext]:
        if isinstance(user_or_id, UserRecord):
            user = user_or_id
        else:
            found = await self.get_user_by_id(user_or_id)
            if found is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{user_or_id}' does not exist.")
            user = found
        user_roles_list = await self.get_user_roles(user.id)
        grants = [g for r in user_roles_list for g in self._role_grants.get(r.id, ())]
        scopes = await self.get_user_rls_scopes(user.id)
        ctx = resolve_user_context(user, user_roles_list, grants, scopes)
        return user, user_roles_list, scopes, ctx

    async def resolve_user_context_for_user(self, user_or_id: UserRecord | str) -> UserContext:
        _, _, _, ctx = await self.get_user_access_bundle(user_or_id)
        return ctx

    async def create_chat_session(
        self,
        *,
        user_id: str,
        dept_id: str = "",
        title: str = "",
        last_mode: str = "auto",
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> ChatSessionRecord:
        sid = (
            session_id.strip() if session_id and session_id.strip() else f"sess_{uuid.uuid4().hex}"
        )
        ref_now = now_utc(now)
        rec = ChatSessionRecord(
            session_id=sid,
            user_id=strip_required(user_id, "user_id"),
            dept_id=dept_id.strip(),
            title=title.strip()[:160],
            last_mode=last_mode.strip() or "auto",
            status="active",
            pending_interrupt_json=None,
            created_at=ref_now,
            updated_at=ref_now,
        )
        self._chat_sessions[sid] = rec
        return rec

    async def get_chat_session(self, session_id: str, *, user_id: str) -> ChatSessionRecord | None:
        sess = self._chat_sessions.get(strip_required(session_id, "session_id"))
        if sess is None or sess.user_id != strip_required(user_id, "user_id"):
            return None
        return sess

    async def list_chat_sessions(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> tuple[list[ChatSessionRecord], int]:
        uid = strip_required(user_id, "user_id")
        limit, offset = validate_pagination(limit, offset)
        owned = [s for s in self._chat_sessions.values() if s.user_id == uid]
        owned.sort(key=lambda s: (-s.updated_at.timestamp(), s.session_id))
        return owned[offset : offset + limit], len(owned)

    async def update_chat_session(
        self,
        session_id: str,
        *,
        user_id: str,
        title: str | None = None,
        last_mode: str | None = None,
        status: str | None = None,
        pending_interrupt_json: dict[str, Any] | None = _UNSET,
        now: datetime | None = None,
    ) -> ChatSessionRecord | None:
        sess = await self.get_chat_session(session_id, user_id=user_id)
        if sess is None:
            return None
        updates: dict[str, Any] = {"updated_at": now_utc(now)}
        if title is not None:
            updates["title"] = title.strip()[:160]
        if last_mode is not None:
            updates["last_mode"] = last_mode.strip() or sess.last_mode
        if status is not None:
            updates["status"] = status.strip() or sess.status
        if pending_interrupt_json is not _UNSET:
            updates["pending_interrupt_json"] = (
                dict(pending_interrupt_json) if pending_interrupt_json is not None else None
            )
        updated = sess.model_copy(update=updates)
        self._chat_sessions[sess.session_id] = updated
        return updated

    async def delete_chat_session(self, session_id: str, *, user_id: str) -> bool:
        sess = await self.get_chat_session(session_id, user_id=user_id)
        if sess is None:
            return False
        del self._chat_sessions[sess.session_id]
        for tid, turn in list(self._chat_turns.items()):
            if turn.session_id == sess.session_id:
                del self._chat_turns[tid]
        return True

    async def save_chat_turn(
        self,
        *,
        session_id: str,
        user_id: str,
        question: str,
        trace_id: str = "",
        requested_mode: str = "standard",
        resolved_mode: str = "standard",
        status: str = "ok",
        summary_text: str = "",
        report_markdown: str = "",
        is_report: bool | None = None,
        report_title: str = "",
        sql_events: Sequence[Mapping[str, Any]] = (),
        chart_blocks: Sequence[Mapping[str, Any]] = (),
        active_obj_ids: Sequence[str] = (),
        token_usage: Mapping[str, Any] | None = None,
        latency_ms: float = 0.0,
        turn_id: str | None = None,
        now: datetime | None = None,
    ) -> ChatTurnRecord:
        sid = strip_required(session_id, "session_id")
        uid = strip_required(user_id, "user_id")
        clean_q = strip_required(question, "question")
        sess = self._chat_sessions.get(sid)
        if sess is None or sess.user_id != uid:
            raise FailClosedError(
                "SESSION_OWNERSHIP_VIOLATION",
                f"Chat session '{sid}' does not exist or is not owned by user.",
            )
        ref_now = now_utc(now)
        indices = [t.turn_index for t in self._chat_turns.values() if t.session_id == sid]
        tid = turn_id.strip() if turn_id and turn_id.strip() else f"turn_{uuid.uuid4().hex}"
        chart_list = [dict(c) for c in chart_blocks]
        eff_is_report = bool(chart_list) if is_report is None else bool(is_report)
        eff_title = report_title.strip()[:120] or (clean_q[:80] if eff_is_report else "")
        rec = ChatTurnRecord(
            id=tid,
            session_id=sid,
            user_id=uid,
            turn_index=(max(indices) + 1) if indices else 1,
            trace_id=trace_id.strip(),
            question=clean_q,
            requested_mode=requested_mode.strip() or "standard",
            resolved_mode=resolved_mode.strip() or "standard",
            status=status.strip() or "ok",
            summary_text=summary_text.strip() or report_markdown.strip()[:240],
            report_markdown=report_markdown,
            is_report=eff_is_report,
            report_title=eff_title,
            sql_events_json=[dict(e) for e in sql_events],
            chart_blocks_json=chart_list,
            active_obj_ids_json=[str(x) for x in active_obj_ids],
            token_usage_json=dict(token_usage) if token_usage else {},
            latency_ms=float(latency_ms),
            created_at=ref_now,
        )
        self._chat_turns[tid] = rec
        self._chat_sessions[sid] = sess.model_copy(
            update={
                "title": sess.title or clean_q[:80],
                "last_mode": requested_mode.strip() or sess.last_mode,
                "status": "active",
                "pending_interrupt_json": None,
                "updated_at": ref_now,
            }
        )
        return rec

    async def list_session_turns(self, session_id: str, *, user_id: str) -> list[ChatTurnRecord]:
        sess = await self.get_chat_session(session_id, user_id=user_id)
        if sess is None:
            return []
        turns = [
            t
            for t in self._chat_turns.values()
            if t.session_id == sess.session_id and t.user_id == sess.user_id
        ]
        turns.sort(key=lambda t: (t.turn_index, t.created_at))
        return turns

    async def register_data_object(
        self,
        meta: DataObjectMeta,
        *,
        session_id: str,
        user_id: str,
        expires_at: datetime,
        status: LineageStatus = LineageStatus.ACTIVE,
        stale_reason: str | None = None,
    ) -> LineageRecord:
        rec = LineageRecord(
            meta=meta,
            session_id=strip_required(session_id, "session_id"),
            user_id=strip_required(user_id, "user_id"),
            status=status,
            stale_reason=stale_reason,
            expires_at=ensure_aware_datetime(expires_at),
        )
        self._data_objects[meta.obj_id] = rec
        return rec

    async def read_object_rows(
        self,
        obj_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 500,
        now: datetime | None = None,
    ) -> ObjectRowsPayload | None:
        uid = strip_required(user_id, "user_id")
        clean_obj = obj_id.strip()
        limit, offset = validate_pagination(limit, offset)
        rec = self._data_objects.get(clean_obj)
        if rec is None and self._lineage_manager is not None:
            for sess in self._chat_sessions.values():
                if sess.user_id != uid:
                    continue
                for candidate in await self._lineage_manager.list_session_objects(sess.session_id):
                    if candidate.meta.obj_id == clean_obj:
                        rec = candidate
                        break
        if rec is None:
            return None
        if rec.user_id:
            if rec.user_id != uid:
                return None
        elif await self.get_chat_session(rec.session_id, user_id=uid) is None:
            return None
        return build_object_rows_from_parquet(
            clean_obj,
            rec,
            self._parquet_store,
            offset=offset,
            limit=limit,
            ref_now=now_utc(now),
        )

    def add_memory_sql_audit_log(self, record: SqlAuditRecord) -> None:
        self._sql_audit_logs.append(record)

    def add_memory_audit_trace(self, record: AuditTraceRecord) -> None:
        self._audit_traces.append(record)

    def add_memory_semantic_table_summary(self, summary: SemanticTableAssetSummary) -> None:
        self._semantic_tables.append(summary)

    async def list_sql_audit_logs(
        self,
        *,
        user_id: str | None = None,
        decision: Literal["allowed", "blocked", "error"] | None = None,
        trace_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SqlAuditRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        items = list(self._sql_audit_logs)
        if user_id:
            items = [x for x in items if x.user_id == user_id.strip()]
        if decision:
            items = [x for x in items if x.decision == decision]
        if trace_id:
            items = [x for x in items if x.trace_id == trace_id.strip()]
        items.sort(key=lambda x: (-x.created_at.timestamp(), x.id))
        return items[offset : offset + limit], len(items)

    async def list_audit_traces(
        self,
        *,
        user_id: str | None = None,
        mode: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditTraceRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        items = list(self._audit_traces)
        if user_id:
            items = [x for x in items if x.user_id == user_id.strip()]
        if mode:
            items = [x for x in items if x.mode == mode.strip()]
        if status:
            items = [x for x in items if x.status == status.strip()]
        items.sort(key=lambda x: (-x.started_at.timestamp(), x.trace_id))
        return items[offset : offset + limit], len(items)

    async def list_semantic_tables_summary(
        self,
        *,
        datasource_id: str | None = None,
        status: str | None = None,
        table_fqns: Collection[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SemanticTableAssetSummary], int]:
        limit, offset = validate_pagination(limit, offset)
        fqn_set = (
            {f.strip().lower() for f in table_fqns if f.strip()} if table_fqns is not None else None
        )
        if fqn_set is not None and not fqn_set:
            return [], 0
        items = list(self._semantic_tables)
        if datasource_id:
            items = [t for t in items if t.datasource_id == datasource_id.strip()]
        if status:
            items = [t for t in items if t.status == status.strip()]
        if fqn_set is not None:
            items = [t for t in items if t.table_fqn.lower() in fqn_set]
        items.sort(key=lambda t: (t.table_fqn, t.id))
        return items[offset : offset + limit], len(items)
