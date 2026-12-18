"""Deterministic architectural import boundary tests for DataPilot.

Enforces the dependency rules declared in AGENTS.md using stdlib AST parsing
so violations fail fast in offline CI before human code review.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "datapilot"
FORBIDDEN_GLOBAL_IMPORTS = frozenset({"asyncpg", "langchain", "sqlalchemy.orm"})
CORE_ALLOWED_ROOT_IMPORTS = frozenset(
    sys.stdlib_module_names | {"cryptography", "pydantic", "pydantic_settings"}
)
AGENT_FORBIDDEN_IMPORTS = frozenset(
    {
        "aiomysql",
        "datapilot.api",
        "datapilot.db",
        "fastapi",
        "psycopg",
        "pymysql",
        "sqlalchemy",
        "starlette",
    }
)
GUARDRAILS_FORBIDDEN_IMPORTS = frozenset(
    {"aiomysql", "datapilot.data.adapters", "psycopg", "pymysql"}
)


def _resolve_import_from(rel: str, node: ast.ImportFrom) -> set[str]:
    if node.level == 0:
        if not node.module:
            return set()
        if node.module == "datapilot":
            return {f"datapilot.{alias.name}" for alias in node.names}
        return {node.module}
    pkg_parts = ("datapilot", *Path(rel).with_suffix("").parts[:-1])
    up = node.level - 1
    if up >= len(pkg_parts):
        return {f"<relative-escape:{'.' * node.level}{node.module or ''}>"}
    base = ".".join(pkg_parts[: len(pkg_parts) - up])
    if node.module:
        return {f"{base}.{node.module}"}
    return {f"{base}.{alias.name}" for alias in node.names}


def _extract_imports(py_file: Path, rel: str) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imports.update(_resolve_import_from(rel, node))
    return imports


def _matches_forbidden(imported: str, forbidden: frozenset[str]) -> bool:
    return any(imported == rule or imported.startswith(f"{rule}.") for rule in forbidden)


def _is_allowed_core_import(imported: str) -> bool:
    if imported == "datapilot.core" or imported.startswith("datapilot.core."):
        return True
    return imported.split(".", 1)[0] in CORE_ALLOWED_ROOT_IMPORTS


def _find_violations(package_root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(package_root.rglob("*.py")):
        rel = py_file.relative_to(package_root).as_posix()
        for imp in sorted(_extract_imports(py_file, rel)):
            if _matches_forbidden(imp, FORBIDDEN_GLOBAL_IMPORTS):
                violations.append(f"{rel}: forbidden global import '{imp}'")
            if rel.startswith("core/"):
                if not _is_allowed_core_import(imp):
                    violations.append(
                        f"{rel}: core/ import '{imp}' is outside the strict whitelist"
                    )
            elif rel.startswith("agent/") and _matches_forbidden(imp, AGENT_FORBIDDEN_IMPORTS):
                violations.append(f"{rel}: agent/ cannot directly import '{imp}'")
            elif rel.startswith("data/guardrails/") and _matches_forbidden(
                imp, GUARDRAILS_FORBIDDEN_IMPORTS
            ):
                violations.append(f"{rel}: data/guardrails/ must stay engine-agnostic, got '{imp}'")
    return violations


def test_datapilot_architecture_import_boundaries() -> None:
    """All modules under src/datapilot must obey AGENTS.md dependency rules."""
    violations = _find_violations(SRC_ROOT)
    assert violations == [], "Architecture boundary violations:\n" + "\n".join(violations)


def test_boundary_checker_catches_forbidden_imports(tmp_path: Path) -> None:
    """Self-test ensuring the AST boundary guard detects real violations."""
    (tmp_path / "core").mkdir()
    (tmp_path / "agent").mkdir()
    (tmp_path / "data" / "guardrails").mkdir(parents=True)
    (tmp_path / "db").mkdir()
    (tmp_path / "core" / "good.py").write_text(
        (
            "from __future__ import annotations\n"
            "import hashlib\n"
            "from cryptography.fernet import MultiFernet\n"
            "from pydantic import BaseModel\n"
            "from pydantic_settings import BaseSettings\n"
            "from .errors import FailClosedError\n"
            "from datapilot.core.policy import FAST_POLICY\n"
        ),
        encoding="utf-8",
    )
    (tmp_path / "core" / "bad_third_party.py").write_text("import httpx\n", encoding="utf-8")
    (tmp_path / "core" / "bad_sibling.py").write_text(
        "from datapilot import db\n", encoding="utf-8"
    )
    (tmp_path / "core" / "bad_relative.py").write_text(
        "from ..db import engine\nfrom .. import agent\n", encoding="utf-8"
    )
    (tmp_path / "agent" / "bad.py").write_text("import pymysql\n", encoding="utf-8")
    (tmp_path / "data" / "guardrails" / "bad.py").write_text(
        "from datapilot.data.adapters import doris\n", encoding="utf-8"
    )
    (tmp_path / "db" / "bad.py").write_text(
        "from sqlalchemy.orm import Session\n", encoding="utf-8"
    )
    violations = _find_violations(tmp_path)
    assert len(violations) == 7
    assert not any("core/good.py" in item for item in violations)
    assert any("core/bad_third_party.py" in item and "httpx" in item for item in violations)
    assert any("core/bad_sibling.py" in item and "datapilot.db" in item for item in violations)
    assert any("core/bad_relative.py" in item and "datapilot.db" in item for item in violations)
    assert any("core/bad_relative.py" in item and "datapilot.agent" in item for item in violations)
