"""Dual-layer pure-data SkillRegistry with strict anti-JS and anti-Python validation."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.contracts import ChartType
from datapilot.core.errors import FailClosedError
from datapilot.core.security import NonEmptyId
from datapilot.db.tables import skills as skills_table

_SKILL_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n(.*))?\Z", re.DOTALL)
_UNSAFE_JS_RE = re.compile(
    r"\bfunction\b\s*\*?\s*(?:[A-Za-z_$][\w$]*\s*)?\("
    r"|=>"
    r"|<\s*/?\s*(?:script|iframe|object|embed|svg)\b"
    r"|(?:javascript|vbscript)\s*:"
    r"|data\s*:\s*text/html"
    r"|\bon[a-z]+\s*="
    r"|\bnew\s+Function\s*\(",
    re.IGNORECASE,
)
_UNSAFE_PY_RE = re.compile(
    r"\bdef\s+[A-Za-z_]\w*\s*\(?|\bfrom\s+[A-Za-z_][\w.]*\s+import\b|"
    r"\bimport\s+[A-Za-z_][\w.]*|\bexec\s*\(|\beval\s*\(|__import__|"
    r"\bsubprocess\b|\bos\.system\b",
    re.IGNORECASE,
)
_UNSAFE_FENCE_RE = re.compile(
    r"(?:```|~~~)\s*(?:python\d*|py|javascript|js|mjs|cjs|jsx|typescript|ts|tsx|"
    r"sh|bash|zsh|shell|powershell|ps1|html|svg)\b",
    re.IGNORECASE,
)


def assert_pure_data_text(value: str, *, field_name: str = "content") -> str:
    """Reject any executable JavaScript, Python, or script code fence payload."""
    if _UNSAFE_JS_RE.search(value):
        raise ValueError(f"Unsafe JavaScript payload rejected in skill {field_name}.")
    if _UNSAFE_PY_RE.search(value):
        raise ValueError(f"Unsafe Python execution construct rejected in skill {field_name}.")
    if _UNSAFE_FENCE_RE.search(value):
        raise ValueError(f"Executable script code fence rejected in skill {field_name}.")
    return value


def assert_pure_data_payload(payload: Any, *, field_name: str = "config_json") -> None:
    """Recursively validate all nested keys and string values against executable scripts."""
    if isinstance(payload, str):
        assert_pure_data_text(payload, field_name=field_name)
    elif isinstance(payload, Mapping):
        for key, val in payload.items():
            assert_pure_data_text(str(key), field_name=f"{field_name}.key")
            assert_pure_data_payload(val, field_name=f"{field_name}.{key}")
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            assert_pure_data_payload(item, field_name=f"{field_name}[{idx}]")


class SkillKind(StrEnum):
    CHART = "chart"
    ANALYSIS = "analysis"


class SkillScope(StrEnum):
    BUILTIN = "builtin"
    ENTERPRISE = "enterprise"
    DEPARTMENT = "department"
    USER = "user"


SCOPE_PRIORITY: dict[SkillScope, int] = {
    SkillScope.BUILTIN: 0,
    SkillScope.ENTERPRISE: 1,
    SkillScope.DEPARTMENT: 2,
    SkillScope.USER: 3,
}


class ChartTemplateConfig(BaseModel):
    """Pure-data declarative chart template configuration (zero executable JS/Python)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chart_type: ChartType
    palette: tuple[str, ...] = ()
    legend_position: Literal["top", "bottom", "left", "right", "none"] = "top"
    show_data_labels: bool = False
    x_axis_label: str = ""
    y_axis_label: str = ""
    y2_axis_label: str = ""
    y_axis_format: Literal["number", "currency", "percent", "compact"] = "number"
    y2_axis_format: Literal["number", "currency", "percent", "compact"] | None = None
    required_encodings: tuple[Literal["x", "y", "y2", "series"], ...] = ()
    stack: bool = False
    sort_order: Literal["none", "asc", "desc"] = "none"
    color_scale: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_safe_fields(self) -> ChartTemplateConfig:
        assert_pure_data_text(self.x_axis_label, field_name="x_axis_label")
        assert_pure_data_text(self.y_axis_label, field_name="y_axis_label")
        assert_pure_data_text(self.y2_axis_label, field_name="y2_axis_label")
        for color in (*self.palette, *self.color_scale):
            assert_pure_data_text(color, field_name="palette")
        return self


class SkillDefinition(BaseModel):
    """Validated pure-data chart template or analysis SOP skill across disk and PG layers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    skill_key: NonEmptyId
    kind: SkillKind
    scope: SkillScope = SkillScope.BUILTIN
    owner_id: str = ""
    name: NonEmptyId
    description: str = ""
    content_markdown: str = ""
    chart_config: ChartTemplateConfig | None = None
    config_json: dict[str, Any] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    is_active: bool = True
    created_by: str = ""

    @field_validator("skill_key")
    @classmethod
    def _normalize_skill_key(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _SKILL_KEY_RE.match(normalized):
            raise ValueError(f"Invalid skill_key format: {value!r}")
        return normalized

    @model_validator(mode="after")
    def _validate_security_and_scope(self) -> SkillDefinition:
        assert_pure_data_text(self.name, field_name="name")
        assert_pure_data_text(self.description, field_name="description")
        assert_pure_data_text(self.content_markdown, field_name="content_markdown")
        assert_pure_data_text(self.created_by, field_name="created_by")
        assert_pure_data_payload(self.config_json, field_name="config_json")

        clean_owner = self.owner_id.strip()
        if self.scope in (SkillScope.USER, SkillScope.DEPARTMENT):
            if not clean_owner:
                raise ValueError(f"Skill scope '{self.scope.value}' requires a non-empty owner_id.")
            object.__setattr__(self, "owner_id", clean_owner)
        else:
            object.__setattr__(self, "owner_id", "")

        if self.kind is SkillKind.CHART:
            if self.chart_config is None:
                if not self.config_json:
                    raise ValueError("Chart skill requires chart_config or config_json.")
                cfg = ChartTemplateConfig.model_validate(self.config_json)
                object.__setattr__(self, "chart_config", cfg)
            else:
                cfg = self.chart_config
            object.__setattr__(self, "config_json", cfg.model_dump(mode="json"))
        elif self.chart_config is not None:
            raise ValueError("Analysis skill must not set chart_config.")
        return self


def _parse_markdown_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(raw_text)
    if not match:
        return {}, raw_text.strip()
    fm_raw, body = match.group(1), match.group(2) or ""
    loaded = yaml.safe_load(fm_raw)
    if loaded is None:
        return {}, body.strip()
    if not isinstance(loaded, Mapping):
        raise ValueError("Skill markdown frontmatter must be a YAML mapping.")
    return dict(loaded), body.strip()


def _extract_heading_title(markdown_body: str, fallback: str) -> str:
    for line in markdown_body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            if title:
                return title
    return fallback


def _row_to_skill(row: Mapping[Any, Any]) -> SkillDefinition:
    kind = SkillKind(str(row["kind"]))
    raw_cfg = dict(row["config_json"] or {})
    return SkillDefinition(
        id=str(row["id"]),
        skill_key=str(row["skill_key"]),
        kind=kind,
        scope=SkillScope(str(row["scope"])),
        owner_id=str(row["owner_id"] or ""),
        name=str(row["name"]),
        description=str(row["description"] or ""),
        content_markdown=str(row["content_markdown"] or ""),
        chart_config=ChartTemplateConfig.model_validate(raw_cfg)
        if kind is SkillKind.CHART
        else None,
        config_json=raw_cfg,
        version=int(row["version"] or 1),
        is_active=bool(row["is_active"]),
        created_by=str(row["created_by"] or ""),
    )


class SkillRegistry:
    """Dual-layer pure-data skill registry overlaying PostgreSQL rows onto built-in templates."""

    def __init__(self, skills_root: Path, engine: AsyncEngine | None = None) -> None:
        self._skills_root = Path(skills_root)
        self._engine = engine
        self._builtin_skills: dict[str, SkillDefinition] = self._load_builtin_skills()

    def _load_builtin_skills(self) -> dict[str, SkillDefinition]:
        loaded: dict[str, SkillDefinition] = {}

        charts_dir = self._skills_root / "charts"
        if charts_dir.is_dir():
            md_files = {p.stem.lower(): p for p in sorted(charts_dir.glob("*.md"))}
            json_files = {p.stem.lower(): p for p in sorted(charts_dir.glob("*.json"))}
            all_chart_keys = sorted(set(md_files) | set(json_files))
            for key in all_chart_keys:
                if key not in md_files or key not in json_files:
                    raise ValueError(
                        f"Built-in chart skill '{key}' must provide paired .md and .json files."
                    )
                md_raw = md_files[key].read_text(encoding="utf-8")
                fm, body = _parse_markdown_frontmatter(md_raw)
                cfg_raw = json.loads(json_files[key].read_text(encoding="utf-8"))
                chart_cfg = ChartTemplateConfig.model_validate(cfg_raw)
                name = str(fm.get("name") or _extract_heading_title(body, key))
                description = str(fm.get("description") or "")
                version = int(fm.get("version") or 1)
                skill = SkillDefinition(
                    id=f"builtin:chart:{key}",
                    skill_key=key,
                    kind=SkillKind.CHART,
                    scope=SkillScope.BUILTIN,
                    owner_id="",
                    name=name,
                    description=description,
                    content_markdown=body,
                    chart_config=chart_cfg,
                    version=version,
                    is_active=True,
                    created_by="builtin",
                )
                loaded[skill.skill_key] = skill

        analysis_dir = self._skills_root / "analysis"
        if analysis_dir.is_dir():
            for md_path in sorted(analysis_dir.glob("*.md")):
                md_raw = md_path.read_text(encoding="utf-8")
                fm, body = _parse_markdown_frontmatter(md_raw)
                if not fm:
                    raise ValueError(
                        f"Built-in analysis skill '{md_path.name}' requires YAML frontmatter."
                    )
                key = str(fm.get("skill_key") or md_path.stem).strip().lower()
                name = str(fm.get("name") or _extract_heading_title(body, key))
                description = str(fm.get("description") or "")
                version = int(fm.get("version") or 1)
                extra_cfg = {
                    k: v
                    for k, v in fm.items()
                    if k not in {"skill_key", "name", "description", "version"}
                }
                skill = SkillDefinition(
                    id=f"builtin:analysis:{key}",
                    skill_key=key,
                    kind=SkillKind.ANALYSIS,
                    scope=SkillScope.BUILTIN,
                    owner_id="",
                    name=name,
                    description=description,
                    content_markdown=body,
                    config_json=extra_cfg,
                    version=version,
                    is_active=True,
                    created_by="builtin",
                )
                loaded[skill.skill_key] = skill

        return loaded

    async def _load_pg_skills(
        self,
        *,
        user_id: str | None = None,
        department_id: str | None = None,
        kind: SkillKind | None = None,
        skill_key: str | None = None,
    ) -> list[SkillDefinition]:
        if self._engine is None:
            return []
        scope_clauses: list[Any] = [skills_table.c.scope == SkillScope.ENTERPRISE.value]
        if department_id:
            scope_clauses.append(
                and_(
                    skills_table.c.scope == SkillScope.DEPARTMENT.value,
                    skills_table.c.owner_id == department_id.strip(),
                )
            )
        if user_id:
            scope_clauses.append(
                and_(
                    skills_table.c.scope == SkillScope.USER.value,
                    skills_table.c.owner_id == user_id.strip(),
                )
            )
        conds: list[Any] = [
            skills_table.c.is_active.is_(True),
            or_(*scope_clauses),
        ]
        if kind is not None:
            conds.append(skills_table.c.kind == kind.value)
        if skill_key is not None:
            conds.append(skills_table.c.skill_key == skill_key.strip().lower())

        stmt = select(skills_table).where(and_(*conds))
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_skill(row) for row in rows]

    async def list_skills(
        self,
        *,
        user_id: str | None = None,
        department_id: str | None = None,
        kind: SkillKind | None = None,
    ) -> list[SkillDefinition]:
        """Return effective active skills after user > department > enterprise > builtin overlay."""
        merged: dict[str, SkillDefinition] = {}
        for key, builtin in self._builtin_skills.items():
            if kind is None or builtin.kind is kind:
                merged[key] = builtin

        pg_rows = await self._load_pg_skills(
            user_id=user_id, department_id=department_id, kind=kind
        )
        for candidate in pg_rows:
            existing = merged.get(candidate.skill_key)
            if existing is None or (
                SCOPE_PRIORITY[candidate.scope] > SCOPE_PRIORITY[existing.scope]
            ):
                merged[candidate.skill_key] = candidate

        return sorted(merged.values(), key=lambda item: (item.kind.value, item.skill_key))

    async def get_skill(
        self,
        skill_key: str,
        *,
        user_id: str | None = None,
        department_id: str | None = None,
    ) -> SkillDefinition | None:
        """Resolve one skill by key with priority user > department > enterprise > builtin."""
        normalized = skill_key.strip().lower()
        winner = self._builtin_skills.get(normalized)
        pg_rows = await self._load_pg_skills(
            user_id=user_id, department_id=department_id, skill_key=normalized
        )
        for candidate in pg_rows:
            if winner is None or SCOPE_PRIORITY[candidate.scope] > SCOPE_PRIORITY[winner.scope]:
                winner = candidate
        return winner

    async def save_pg_skill(self, skill: SkillDefinition) -> SkillDefinition:
        """Validate and upsert a PG-layered skill (user/department/enterprise)."""
        if self._engine is None:
            raise FailClosedError(
                "SKILL_STORE_UNCONFIGURED", "PostgreSQL engine is required to save skills."
            )
        if skill.scope is SkillScope.BUILTIN:
            raise ValueError("Built-in skills are file-backed and cannot be saved to PostgreSQL.")
        validated = SkillDefinition.model_validate(skill.model_dump())
        now = datetime.now(UTC)
        skill_id = validated.id or str(uuid.uuid4())
        values: dict[str, Any] = {
            "id": skill_id,
            "skill_key": validated.skill_key,
            "kind": validated.kind.value,
            "scope": validated.scope.value,
            "owner_id": validated.owner_id,
            "name": validated.name,
            "description": validated.description,
            "content_markdown": validated.content_markdown,
            "config_json": dict(validated.config_json),
            "version": validated.version,
            "is_active": validated.is_active,
            "created_by": validated.created_by,
            "created_at": now,
            "updated_at": now,
        }
        stmt = (
            pg_insert(skills_table)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[
                    skills_table.c.skill_key,
                    skills_table.c.scope,
                    skills_table.c.owner_id,
                ],
                set_={
                    k: v
                    for k, v in values.items()
                    if k not in {"id", "skill_key", "scope", "owner_id", "created_at"}
                },
            )
            .returning(skills_table)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_skill(row)

    async def deactivate_pg_skill(
        self, skill_key: str, scope: SkillScope, owner_id: str = ""
    ) -> bool:
        """Deactivate a PG skill so callers fall back cleanly to lower-priority layers."""
        if self._engine is None:
            raise FailClosedError(
                "SKILL_STORE_UNCONFIGURED", "PostgreSQL engine is required to deactivate skills."
            )
        if scope is SkillScope.BUILTIN:
            raise ValueError("Built-in skills cannot be deactivated in PostgreSQL.")
        normalized_owner = (
            owner_id.strip() if scope in (SkillScope.USER, SkillScope.DEPARTMENT) else ""
        )
        now = datetime.now(UTC)
        stmt = (
            update(skills_table)
            .where(
                and_(
                    skills_table.c.skill_key == skill_key.strip().lower(),
                    skills_table.c.scope == scope.value,
                    skills_table.c.owner_id == normalized_owner,
                )
            )
            .values(is_active=False, updated_at=now)
        )
        async with self._engine.begin() as conn:
            res = await conn.execute(stmt)
        return (res.rowcount or 0) > 0
