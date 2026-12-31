"""Deterministic architectural and safety boundary tests for DataPilot.

Enforces AGENTS.md rules offline via stdlib AST parsing and file scans so
violations fail fast in CI before human review.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "datapilot"
SKILLS_ROOT = REPO_ROOT / "skills"
WEB_SRC_ROOT = REPO_ROOT / "web" / "src"

FORBIDDEN_GLOBAL_IMPORTS = frozenset({"asyncpg", "langchain", "sqlalchemy.orm"})
CORE_ALLOWED_ROOT_IMPORTS = frozenset(
    sys.stdlib_module_names | {"cryptography", "pydantic", "pydantic_settings"}
)
AGENT_FORBIDDEN_IMPORTS = frozenset(
    {
        "aiomysql",
        "datapilot.api",
        "datapilot.db",
        "duckdb",
        "fastapi",
        "psycopg",
        "pyarrow",
        "pymysql",
        "sqlalchemy",
        "starlette",
    }
)
GUARDRAILS_FORBIDDEN_IMPORTS = frozenset(
    {"aiomysql", "datapilot.data.adapters", "psycopg", "pymysql"}
)
OBSERVABILITY_FORBIDDEN_IMPORTS = frozenset(
    {
        "aiomysql",
        "datapilot.agent",
        "datapilot.api",
        "datapilot.data",
        "datapilot.db",
        "datapilot.llm",
        "datapilot.memory",
        "datapilot.semantic",
        "duckdb",
        "fastapi",
        "psycopg",
        "pyarrow",
        "pymysql",
        "sqlalchemy",
        "starlette",
    }
)
GUARDRAILS_FORBIDDEN_ENGINES = frozenset({"doris", "mysql"})
FORBIDDEN_SKILL_EXTENSIONS = frozenset({".py", ".sh", ".bash", ".js", ".mjs", ".ts", ".ps1"})
SKILL_JS_FORMATTER_RE = re.compile(r"\bformatter\s*:\s*(?:async\s+)?function\b")
WEB_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx"})
WEB_UNSAFE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eval(", re.compile(r"\beval\s*\(")),
    ("new Function", re.compile(r"\bnew\s+Function\s*\(")),
    ("dangerouslySetInnerHTML", re.compile(r"\bdangerouslySetInnerHTML\b")),
)
SECRET_SCAN_ROOTS: tuple[str, ...] = (
    "src",
    "tests",
    "web/src",
    "deploy",
    "evals",
    "scripts",
    ".github",
)
SECRET_SCAN_SKIP_DIRS = frozenset({"node_modules", "__pycache__", ".venv", "dist", ".git"})
SECRET_SCAN_SKIP_FILES = frozenset({".env.example", "uv.lock", "pnpm-lock.yaml"})
SECRET_SCAN_SKIP_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".pdf", ".parquet", ".pyc", ".woff2"}
)
SECRET_ALLOW_MARKER = "secret-scan: allow-test-fixture"
REPO_HIGH_CONFIDENCE_SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("google_oauth_or_gemini_key", re.compile(r"AQ\.[A-Za-z0-9_-]{20,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|live-|ant-)?[A-Za-z0-9_-]{20,}")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
)
RUNTIME_PASSWORD_LITERAL_RE = re.compile(
    r"""\b(?:password|passwd|db_password)\s*[:=]\s*['"](?!replace-with-|changeme|example|dummy|\$\{|<)[^'"\s]{6,}['"]""",
    re.IGNORECASE,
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


def _extract_imports(tree: ast.AST, rel: str) -> set[str]:
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imports.update(_resolve_import_from(rel, node))
    return imports


def _extract_engine_literals(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        val = node.value.lower()
        return {val} if val in GUARDRAILS_FORBIDDEN_ENGINES else set()
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        found: set[str] = set()
        for elt in node.elts:
            found.update(_extract_engine_literals(elt))
        return found
    if isinstance(node, ast.Dict):
        found = set()
        for key in node.keys:
            if key is not None:
                found.update(_extract_engine_literals(key))
        return found
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "list", "set", "tuple"}
    ):
        found = set()
        for arg in node.args:
            found.update(_extract_engine_literals(arg))
        return found
    return set()


def _find_engine_branch_violations(tree: ast.AST, rel: str) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for idx, op in enumerate(node.ops):
                if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn, ast.Is, ast.IsNot)):
                    continue
                matched = _extract_engine_literals(operands[idx]) | _extract_engine_literals(
                    operands[idx + 1]
                )
                for engine in sorted(matched):
                    violations.append(
                        f"{rel}:{node.lineno}: data/guardrails/ forbids engine branch "
                        f"comparison against '{engine}'"
                    )
        elif isinstance(node, ast.match_case):
            matched_case: set[str] = set()
            for sub in ast.walk(node.pattern):
                if isinstance(sub, ast.MatchValue):
                    matched_case.update(_extract_engine_literals(sub.value))
            for engine in sorted(matched_case):
                violations.append(
                    f"{rel}:{node.pattern.lineno}: data/guardrails/ forbids engine match/case "
                    f"branch on '{engine}'"
                )
    return violations


def _matches_forbidden(imported: str, forbidden: frozenset[str]) -> bool:
    return any(imported == rule or imported.startswith(f"{rule}.") for rule in forbidden)


def _is_allowed_core_import(imported: str) -> bool:
    if imported == "datapilot.core" or imported.startswith("datapilot.core."):
        return True
    return imported.split(".", 1)[0] in CORE_ALLOWED_ROOT_IMPORTS


def _find_python_violations(package_root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(package_root.rglob("*.py")):
        rel = py_file.relative_to(package_root).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for imp in sorted(_extract_imports(tree, rel)):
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
            elif rel.startswith("observability/") and _matches_forbidden(
                imp, OBSERVABILITY_FORBIDDEN_IMPORTS
            ):
                violations.append(f"{rel}: observability/ cannot import '{imp}'")
        if rel.startswith("data/guardrails/"):
            violations.extend(_find_engine_branch_violations(tree, rel))
    return violations


def _find_skill_violations(skills_root: Path) -> list[str]:
    if not skills_root.exists():
        return []
    violations: list[str] = []
    for path in sorted(skills_root.rglob("*")):
        if not path.is_file() or path.name == ".gitkeep":
            continue
        rel = path.relative_to(skills_root).as_posix()
        if path.suffix.lower() in FORBIDDEN_SKILL_EXTENSIONS:
            violations.append(f"skills/{rel}: forbidden executable extension '{path.suffix}'")
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        if SKILL_JS_FORMATTER_RE.search(content):
            violations.append(f"skills/{rel}: forbidden JS formatter function")
    return violations


def _find_web_violations(web_src_root: Path) -> list[str]:
    if not web_src_root.exists():
        return []
    violations: list[str] = []
    for path in sorted(web_src_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in WEB_EXTENSIONS:
            continue
        rel = path.relative_to(web_src_root).as_posix()
        content = path.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in WEB_UNSAFE_PATTERNS:
            if pattern.search(content):
                violations.append(f"web/src/{rel}: forbidden unsafe pattern '{label}'")
    return violations


def _find_secret_violations(repo_root: Path) -> list[str]:
    violations: list[str] = []
    for root_name in SECRET_SCAN_ROOTS:
        scan_root = repo_root / root_name
        if not scan_root.exists():
            continue
        for path in sorted(scan_root.rglob("*")):
            if not path.is_file():
                continue
            if any(part in SECRET_SCAN_SKIP_DIRS for part in path.parts):
                continue
            if path.name in SECRET_SCAN_SKIP_FILES:
                continue
            if path.suffix.lower() in SECRET_SCAN_SKIP_SUFFIXES:
                continue
            rel = path.relative_to(repo_root).as_posix()
            is_test_file = rel.startswith("tests/") or rel.endswith(
                (".test.ts", ".test.tsx", ".spec.ts")
            )
            text = path.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if is_test_file and SECRET_ALLOW_MARKER in line:
                    continue
                for label, pattern in REPO_HIGH_CONFIDENCE_SECRETS:
                    if pattern.search(line):
                        violations.append(f"{rel}:{lineno}: potential secret ({label})")
                if not is_test_file and RUNTIME_PASSWORD_LITERAL_RE.search(line):
                    violations.append(f"{rel}:{lineno}: hardcoded password literal")
    return violations


def test_no_hardcoded_secrets_in_repository() -> None:
    """Repository files must not contain hardcoded API keys, private keys, or DB passwords."""
    violations = _find_secret_violations(REPO_ROOT)
    assert violations == [], "Secret scan violations:\n" + "\n".join(violations)


def test_secret_scanner_catches_leaks(tmp_path: Path) -> None:
    """Self-test ensuring the repo-wide secret scanner catches keys and hardcoded passwords."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "leak.py").write_text(
        f'KEY = "{"AIza" + "A" * 24}"\npassword = "{"prod" + "Secret99"}"\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "safe.py").write_text(
        'password = "replace-with-your-password"\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "fixture.py").write_text(
        f'FAKE_KEY = "{"sk-" + "1" * 24}"  # {SECRET_ALLOW_MARKER}\n'
        f'LEAK_KEY = "{"ghp_" + "9" * 32}"\n',
        encoding="utf-8",
    )
    violations = _find_secret_violations(tmp_path)
    assert any("src/leak.py:1" in v and "google_api_key" in v for v in violations)
    assert any("src/leak.py:2" in v and "hardcoded password" in v for v in violations)
    assert any("tests/fixture.py:2" in v and "github_pat" in v for v in violations)
    assert not any("src/safe.py" in v for v in violations)
    assert not any("tests/fixture.py:1" in v for v in violations)


def test_datapilot_architecture_import_boundaries() -> None:
    """All modules under src/datapilot must obey AGENTS.md dependency rules."""
    violations = _find_python_violations(SRC_ROOT)
    assert violations == [], "Architecture boundary violations:\n" + "\n".join(violations)


def test_skills_safety_boundaries() -> None:
    """Files under skills/ must not contain executable scripts or JS formatters."""
    violations = _find_skill_violations(SKILLS_ROOT)
    assert violations == [], "Skills safety violations:\n" + "\n".join(violations)


def test_web_safety_boundaries() -> None:
    """Files under web/src/ must not use eval, new Function, or dangerouslySetInnerHTML."""
    violations = _find_web_violations(WEB_SRC_ROOT)
    assert violations == [], "Web safety violations:\n" + "\n".join(violations)


def test_boundary_checker_catches_forbidden_imports(tmp_path: Path) -> None:
    """Self-test ensuring the AST boundary guard detects real violations."""
    (tmp_path / "core").mkdir()
    (tmp_path / "agent").mkdir()
    (tmp_path / "data" / "guardrails").mkdir(parents=True)
    (tmp_path / "db").mkdir()
    (tmp_path / "observability").mkdir()
    (tmp_path / "core" / "good.py").write_text(
        (
            "from __future__ import annotations\n"
            "from cryptography.fernet import MultiFernet\n"
            "from pydantic import BaseModel\n"
            "from .errors import FailClosedError\n"
        ),
        encoding="utf-8",
    )
    (tmp_path / "core" / "bad.py").write_text("import httpx\n", encoding="utf-8")
    (tmp_path / "core" / "bad_rel.py").write_text("from ..db import engine\n", encoding="utf-8")
    (tmp_path / "agent" / "bad.py").write_text("import pymysql\n", encoding="utf-8")
    (tmp_path / "agent" / "bad_duckdb.py").write_text("import duckdb\n", encoding="utf-8")
    (tmp_path / "agent" / "bad_pyarrow.py").write_text(
        "import pyarrow.parquet as pq\n", encoding="utf-8"
    )
    (tmp_path / "data" / "guardrails" / "bad.py").write_text(
        "from datapilot.data.adapters import doris\n", encoding="utf-8"
    )
    (tmp_path / "db" / "bad.py").write_text(
        "from sqlalchemy.orm import Session\n", encoding="utf-8"
    )
    (tmp_path / "observability" / "bad_api.py").write_text(
        "from fastapi import Request\nfrom datapilot.db import tables\n", encoding="utf-8"
    )
    (tmp_path / "observability" / "good.py").write_text(
        "import logging\nimport structlog\nfrom datapilot.core.env import AppEnv\n",
        encoding="utf-8",
    )
    violations = _find_python_violations(tmp_path)
    assert len(violations) == 9
    assert any("bad_duckdb.py" in item and "'duckdb'" in item for item in violations)
    assert any("bad_pyarrow.py" in item and "'pyarrow.parquet'" in item for item in violations)
    assert any("observability/bad_api.py" in item and "'fastapi'" in item for item in violations)
    assert any(
        "observability/bad_api.py" in item and "'datapilot.db'" in item for item in violations
    )
    assert not any("core/good.py" in item for item in violations)
    assert not any("observability/good.py" in item for item in violations)


def test_boundary_checker_catches_engine_branches(tmp_path: Path) -> None:
    """Self-test ensuring guardrails engine-specific branch comparisons are caught."""
    guardrails_dir = tmp_path / "data" / "guardrails"
    guardrails_dir.mkdir(parents=True)
    (guardrails_dir / "bad.py").write_text(
        (
            "def check(dialect: str) -> bool:\n"
            '    if dialect == "doris":\n'
            "        return True\n"
            "    match dialect:\n"
            '        case "mysql":\n'
            "            return False\n"
            "        case _:\n"
            "            return True\n"
        ),
        encoding="utf-8",
    )
    violations = _find_python_violations(tmp_path)
    assert any("'doris'" in item for item in violations)
    assert any("'mysql'" in item for item in violations)


def test_skill_and_web_scanners_catch_violations(tmp_path: Path) -> None:
    """Self-test ensuring skills/ and web/src/ safety scanners catch unsafe files."""
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / ".gitkeep").write_text("", encoding="utf-8")
    (skills / "run.py").write_text("print('hi')\n", encoding="utf-8")
    (skills / "chart.json").write_text('{"formatter": "x"}', encoding="utf-8")
    (skills / "bad.md").write_text("formatter: function(v) { return v; }", encoding="utf-8")
    skill_violations = _find_skill_violations(skills)
    assert any("run.py" in item for item in skill_violations)
    assert any("bad.md" in item for item in skill_violations)
    assert not any("chart.json" in item for item in skill_violations)

    web_src = tmp_path / "web" / "src"
    web_src.mkdir(parents=True)
    (web_src / "safe.tsx").write_text("export const A = () => <div />;\n", encoding="utf-8")
    (web_src / "unsafe.tsx").write_text(
        "const f = new Function('return 1');\nconst el = <div dangerouslySetInnerHTML={{}} />;\n",
        encoding="utf-8",
    )
    web_violations = _find_web_violations(web_src)
    assert any("new Function" in item for item in web_violations)
    assert any("dangerouslySetInnerHTML" in item for item in web_violations)
    assert not any("web/src/safe.tsx" in item for item in web_violations)
