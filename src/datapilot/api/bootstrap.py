"""Environment-driven initial admin bootstrap, default roles, and dev-only demo seeding."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from datapilot.api.auth import hash_password, normalize_email
from datapilot.api.config import ApiSettings
from datapilot.api.rbac import RlsScopeInput, RoleTableGrantRecord, UserRecord, UserStatus
from datapilot.api.store import DemoAccountHint, RoleWithGrants, WorkbenchStore
from datapilot.core.errors import FailClosedError

DEFAULT_ROLE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("admin_analyst", "系统管理员（全量分析）", "拥有全量授权表与行级数据访问及管理后台权限"),
    (
        "growth_analyst",
        "增长投放分析师",
        "分析投放消耗、ROI 与渠道转化，受用户级国家/区域 RLS 约束",
    ),
    ("subscription_analyst", "会员订阅分析师", "分析 App 会员订阅、续费留存与 LTV 指标"),
    ("viewer", "基础只读访客", "最小只读查看权限，需按需追加表和行级范围"),
)

_DEMO_ACCOUNTS: tuple[
    tuple[str, str, str, UserStatus, bool, tuple[str, ...], tuple[RlsScopeInput, ...], str, str],
    ...,
] = (
    (
        "admin@datapilot.local",
        "系统管理员",
        "platform",
        "active",
        True,
        ("admin_analyst",),
        (RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True),),
        "管理员 · 全量权限",
        "全量表/行权限 + 管理后台",
    ),
    (
        "growth_us@datapilot.local",
        "美国投放分析师",
        "growth",
        "active",
        False,
        ("growth_analyst",),
        (RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",)),),
        "增长投放分析师",
        "仅限 US 国家数据（RLS: country = 'US'）",
    ),
    (
        "growth_eu@datapilot.local",
        "欧洲投放分析师",
        "growth",
        "active",
        False,
        ("growth_analyst",),
        (RlsScopeInput(table_fqn="*", column_name="country", op="in", values=("UK", "DE")),),
        "增长投放分析师",
        "仅限 UK/DE 国家数据（RLS: country IN ('DE','UK')）",
    ),
    (
        "pending@datapilot.local",
        "待审批新同事",
        "",
        "pending_approval",
        False,
        (),
        (),
        "待审批账号",
        "零权限（等待管理员审批开通）",
    ),
)

_DEV_PASSWORD_HINT = "请使用本地开发环境启动时配置的演示口令（DATAPILOT_DEMO_PASSWORD）"


async def ensure_default_roles(
    store: WorkbenchStore,
    *,
    table_grants_by_role: Mapping[str, Sequence[RoleTableGrantRecord]] | None = None,
) -> dict[str, RoleWithGrants]:
    """Idempotently ensure system default roles exist and optionally attach table grants."""
    ensured: dict[str, RoleWithGrants] = {}
    for role_key, display_name, description in DEFAULT_ROLE_SPECS:
        grants = table_grants_by_role.get(role_key) if table_grants_by_role is not None else None
        if grants is None:
            existing = await store.get_role_by_key(role_key)
            if existing is not None:
                ensured[role_key] = existing
                continue
        ensured[role_key] = await store.upsert_role(
            role_key=role_key,
            display_name=display_name,
            description=description,
            is_system=True,
            table_grants=grants,
        )
    if table_grants_by_role is not None:
        for extra_key, extra_grants in table_grants_by_role.items():
            norm_key = extra_key.strip().lower()
            if norm_key and norm_key not in ensured:
                ensured[norm_key] = await store.upsert_role(
                    role_key=norm_key,
                    display_name=norm_key,
                    description="",
                    is_system=False,
                    table_grants=extra_grants,
                )
    return ensured


async def bootstrap_initial_admin(
    store: WorkbenchStore,
    settings: ApiSettings,
    *,
    table_grants_by_role: Mapping[str, Sequence[RoleTableGrantRecord]] | None = None,
) -> UserRecord | None:
    """Create or ensure the initial administrator from environment settings only."""
    if settings.bootstrap_admin_email is None or settings.bootstrap_admin_password is None:
        return None
    roles_map = await ensure_default_roles(store, table_grants_by_role=table_grants_by_role)
    admin_role = roles_map["admin_analyst"].role
    clean_email = normalize_email(settings.bootstrap_admin_email)
    now = datetime.now(UTC)
    existing = await store.get_user_by_email(clean_email)
    if existing is not None:
        existing_roles = await store.get_user_roles(existing.id)
        role_ids = list(dict.fromkeys([*(r.id for r in existing_roles), admin_role.id]))
        updated = await store.approve_user(
            existing.id,
            approved_by="system_bootstrap",
            dept_id=existing.dept_id or settings.bootstrap_admin_dept,
            role_ids=role_ids,
            rls_scopes=(await _existing_or_full_scopes(store, existing.id)),
            is_admin=True,
            now=now,
        )
        return updated

    pw_hash = hash_password(settings.bootstrap_admin_password.get_secret_value())
    created = await store.create_user(
        email=clean_email,
        display_name=settings.bootstrap_admin_name,
        password_hash=pw_hash,
        dept_id=settings.bootstrap_admin_dept,
        requested_dept=settings.bootstrap_admin_dept,
        apply_reason="Initial system administrator bootstrap",
        is_admin=True,
        status="active",
        approved_by="system_bootstrap",
        approved_at=now,
        now=now,
    )
    await store.set_user_roles(created.id, [admin_role.id], now=now)
    await store.set_user_rls_scopes(
        created.id,
        [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)],
        now=now,
    )
    return created


async def _existing_or_full_scopes(store: WorkbenchStore, user_id: str) -> list[RlsScopeInput]:
    existing = await store.get_user_rls_scopes(user_id)
    if existing:
        return [
            RlsScopeInput(
                table_fqn=s.table_fqn,
                column_name=s.column_name,
                op=s.op,
                values=s.values,
                allow_all_rows=s.allow_all_rows,
            )
            for s in existing
        ]
    return [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)]


async def seed_demo_accounts(
    store: WorkbenchStore,
    settings: ApiSettings,
    *,
    demo_password: str,
    table_grants_by_role: Mapping[str, Sequence[RoleTableGrantRecord]] | None = None,
) -> list[DemoAccountHint]:
    """Seed idempotent local demo accounts strictly in dev/test environments."""
    if settings.app_env not in {"dev", "test"}:
        raise FailClosedError(
            "DEMO_SEED_FORBIDDEN_IN_PROD",
            f"Demo account seeding is strictly forbidden when app_env='{settings.app_env}'.",
        )

    # Validate password length policy before mutating any state.
    hash_password(demo_password)
    roles_map = await ensure_default_roles(store, table_grants_by_role=table_grants_by_role)
    now = datetime.now(UTC)
    hints: list[DemoAccountHint] = []

    for (
        email,
        display_name,
        dept_id,
        status,
        is_admin,
        role_keys,
        scopes,
        role_label,
        scope_summary,
    ) in _DEMO_ACCOUNTS:
        existing = await store.get_user_by_email(email)
        if existing is None:
            user = await store.create_user(
                email=email,
                display_name=display_name,
                password_hash=hash_password(demo_password),
                dept_id=dept_id,
                requested_dept=dept_id or "product",
                apply_reason="Local dev demo account" if status == "active" else "申请开通分析权限",
                is_admin=is_admin,
                status=status,
                approved_by="dev_demo_seed" if status == "active" else None,
                approved_at=now if status == "active" else None,
                now=now,
            )
        else:
            user = existing
        if role_keys:
            role_ids = [roles_map[key].role.id for key in role_keys if key in roles_map]
            await store.set_user_roles(user.id, role_ids, now=now)
        if scopes:
            await store.set_user_rls_scopes(user.id, scopes, now=now)
        hints.append(
            DemoAccountHint(
                email=user.email,
                display_name=user.display_name,
                role_label=role_label,
                scope_summary=scope_summary,
                password_hint=_DEV_PASSWORD_HINT,
            )
        )
    return hints


__all__ = [
    "DEFAULT_ROLE_SPECS",
    "bootstrap_initial_admin",
    "ensure_default_roles",
    "seed_demo_accounts",
]
