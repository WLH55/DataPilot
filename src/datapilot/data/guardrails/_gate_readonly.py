"""Gate 2.1: Read-only SQL syntax, comment/hint scanner, and star-projection prohibition."""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from datapilot.data.guardrails.models import GuardrailViolation

_ALLOWED_ROOT_NODES = (exp.Select, exp.Union, exp.Subquery)
_FORBIDDEN_NODE_NAMES = (
    "Alter",
    "Cache",
    "Command",
    "Commit",
    "Copy",
    "Create",
    "Delete",
    "Describe",
    "Drop",
    "Grant",
    "Hint",
    "Insert",
    "Into",
    "LoadData",
    "Lock",
    "Merge",
    "Parameter",
    "PropertyEQ",
    "Revoke",
    "Rollback",
    "SessionParameter",
    "Set",
    "SetItem",
    "Show",
    "Transaction",
    "TruncateTable",
    "Update",
    "Use",
)
_FORBIDDEN_AST_NODES: tuple[type[exp.Expr], ...] = tuple(
    cls for name in _FORBIDDEN_NODE_NAMES if (cls := getattr(exp, name, None)) is not None
)
_DANGEROUS_FUNCTIONS = frozenset(
    {
        "benchmark",
        "get_lock",
        "is_free_lock",
        "is_used_lock",
        "load_file",
        "pg_read_file",
        "pg_sleep",
        "release_lock",
        "sleep",
        "sys_eval",
        "sys_exec",
    }
)


def _is_dash_comment_start(sql: str, index: int, *, require_space: bool) -> bool:
    n = len(sql)
    if index + 1 >= n or sql[index] != "-" or sql[index + 1] != "-":
        return False
    if not require_space or index + 2 >= n:
        return True
    nxt = sql[index + 2]
    return nxt.isspace() or ord(nxt) < 0x20


def _scan_executable_comment_or_hint(sql: str, *, require_dash_space: bool) -> bool:
    i = 0
    n = len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote is not None:
            if quote in ("'", '"') and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "#" or _is_dash_comment_start(sql, i, require_space=require_dash_space):
            newline = sql.find("\n", i + 1)
            i = n if newline == -1 else newline + 1
            continue
        if ch == "/" and i + 2 < n and sql[i + 1] == "*" and sql[i + 2] in ("!", "+"):
            return True
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        i += 1
    return False


def has_executable_comment_or_hint(sql: str) -> bool:
    """Detect executable comments ('/*!') or hints ('/*+') under both MySQL and ANSI '--' rules."""
    return _scan_executable_comment_or_hint(
        sql, require_dash_space=True
    ) or _scan_executable_comment_or_hint(sql, require_dash_space=False)


def _validate_ast_readonly(
    sql: str,
    *,
    dialect: str,
    forbid_external_catalog: bool,
    allow_star: bool = False,
) -> tuple[exp.Expr | None, list[GuardrailViolation]]:
    """Gate 2.1: parse single read-only SELECT/UNION and reject unsafe constructs."""
    violations: list[GuardrailViolation] = []
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        violations.append(
            GuardrailViolation(
                code="empty_sql",
                gate="gate_2_1_readonly",
                message="SQL 不能为空",
            )
        )
        return None, violations

    if has_executable_comment_or_hint(cleaned):
        violations.append(
            GuardrailViolation(
                code="executable_comment_or_hint_forbidden",
                gate="gate_2_1_readonly",
                message="禁止在 SQL 中使用可执行注释（/*!...*/）或优化器 Hint（/*+...*/）",
            )
        )
        return None, violations

    try:
        statements = [stmt for stmt in sqlglot.parse(cleaned, read=dialect) if stmt is not None]
    except SqlglotError as exc:
        violations.append(
            GuardrailViolation(
                code="sql_syntax_error",
                gate="gate_2_1_readonly",
                message=f"SQL 语法解析失败: {exc}",
            )
        )
        return None, violations

    if len(statements) != 1:
        violations.append(
            GuardrailViolation(
                code="multiple_statements_forbidden",
                gate="gate_2_1_readonly",
                message="禁止多语句拼接，仅允许单条只读 SELECT 查询",
            )
        )
        return None, violations

    root = statements[0]
    while (
        isinstance(root, exp.Subquery)
        and root.this is not None
        and not root.args.get("order")
        and not root.args.get("limit")
        and not root.args.get("offset")
    ):
        root = root.this

    if not isinstance(root, _ALLOWED_ROOT_NODES):
        violations.append(
            GuardrailViolation(
                code="non_readonly_statement",
                gate="gate_2_1_readonly",
                message=f"仅允许只读 SELECT/UNION 查询，禁止语句类型: {type(root).__name__}",
            )
        )
        return None, violations

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_AST_NODES):
            violations.append(
                GuardrailViolation(
                    code="forbidden_sql_construct",
                    gate="gate_2_1_readonly",
                    message=f"SQL 包含禁止的写操作、会话变量或危险语法: {type(node).__name__}",
                )
            )
            return None, violations
        if isinstance(node, exp.With) and node.args.get("recursive"):
            violations.append(
                GuardrailViolation(
                    code="recursive_cte_forbidden",
                    gate="gate_2_1_readonly",
                    message="禁止使用 WITH RECURSIVE 递归查询以防无限循环耗尽资源",
                )
            )
            return None, violations
        if isinstance(node, (exp.Limit, exp.Offset)):
            if any(isinstance(sub, (exp.Select, exp.Subquery, exp.Union)) for sub in node.walk()):
                violations.append(
                    GuardrailViolation(
                        code="limit_subquery_forbidden",
                        gate="gate_2_1_readonly",
                        message="禁止在 LIMIT / OFFSET 子句中嵌套子查询",
                    )
                )
                return None, violations
        if isinstance(node, exp.Union):
            for clause_name in ("order", "limit", "offset"):
                clause = node.args.get(clause_name)
                if isinstance(clause, exp.Expr) and any(
                    isinstance(sub, (exp.Select, exp.Subquery, exp.Union)) for sub in clause.walk()
                ):
                    violations.append(
                        GuardrailViolation(
                            code="union_clause_subquery_forbidden",
                            gate="gate_2_1_readonly",
                            message=f"禁止在 UNION {clause_name.upper()} 子句中嵌套子查询",
                        )
                    )
                    return None, violations
        if isinstance(node, exp.Placeholder):
            violations.append(
                GuardrailViolation(
                    code="placeholder_forbidden",
                    gate="gate_2_1_readonly",
                    message="护栏待检 SQL 禁止包含未绑定参数占位符",
                )
            )
            return None, violations
        if isinstance(node, exp.Table):
            if node.args.get("joins"):
                violations.append(
                    GuardrailViolation(
                        code="parenthesized_join_forbidden",
                        gate="gate_2_1_readonly",
                        message="禁止在 FROM 中用括号包裹 JOIN，请展开为标准 FROM a JOIN b 写法",
                    )
                )
                return None, violations
            if isinstance(node.this, (exp.Func, exp.Anonymous)):
                violations.append(
                    GuardrailViolation(
                        code="table_valued_function_forbidden",
                        gate="gate_2_1_readonly",
                        message=f"禁止在 FROM/JOIN 中调用表值函数: {node.this.sql_name()}",
                    )
                )
                return None, violations
            if (
                forbid_external_catalog
                and node.catalog
                and node.catalog.strip().casefold() != "internal"
            ):
                violations.append(
                    GuardrailViolation(
                        code="external_catalog_forbidden",
                        gate="gate_2_1_readonly",
                        message=f"禁止访问外部联邦 Catalog: {node.catalog}",
                    )
                )
                return None, violations
        if isinstance(node, exp.Anonymous) and node.name.casefold() in _DANGEROUS_FUNCTIONS:
            violations.append(
                GuardrailViolation(
                    code="dangerous_function_forbidden",
                    gate="gate_2_1_readonly",
                    message=f"禁止调用危险系统函数: {node.name}",
                )
            )
            return None, violations
        if isinstance(node, exp.Func) and node.sql_name().casefold() in _DANGEROUS_FUNCTIONS:
            violations.append(
                GuardrailViolation(
                    code="dangerous_function_forbidden",
                    gate="gate_2_1_readonly",
                    message=f"禁止调用危险系统函数: {node.sql_name()}",
                )
            )
            return None, violations
        if not allow_star and isinstance(node, exp.Star):
            if not isinstance(node.parent, exp.Count):
                violations.append(
                    GuardrailViolation(
                        code="select_star_forbidden",
                        gate="gate_2_1_readonly",
                        message=(
                            "禁止使用 SELECT * 或 table.*（仅放行 COUNT(*)），"
                            "请显式写出需要查询的列名"
                        ),
                    )
                )
                return None, violations

    return root, violations
