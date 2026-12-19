"""Engine-agnostic SQL AST four-gate guardrails, RLS subquery rewriter, and cache gate."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import sqlglot
from sqlglot import Dialect, ErrorLevel, TokenType, exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.optimizer.scope import Scope, build_scope, traverse_scope

from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import FilterScalar, RowFilter, TableGrant
from datapilot.data.guardrails.models import (
    GuardrailContext,
    GuardrailResult,
    SqlCacheEntry,
    TableGuardrailSpec,
    build_sql_cache_key,
)

_ALLOWED_ROOT_TYPES: tuple[type[exp.Expr], ...] = (exp.Select, exp.Union, exp.Intersect, exp.Except)
_CHILD_SCOPE_TYPES: tuple[type[exp.Expr], ...] = (*_ALLOWED_ROOT_TYPES, exp.Subquery, exp.With)
_ALIAS_CLAUSES: tuple[type[exp.Expr], ...] = (exp.Group, exp.Having, exp.Order, exp.Qualify)
_FORBIDDEN_AST_TYPES: tuple[type[exp.Expr], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Merge,
    exp.Command,
    exp.Into,
    exp.Set,
    exp.Grant,
    exp.Revoke,
    exp.Copy,
    exp.LoadData,
    exp.TruncateTable,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
    exp.Install,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Lock,
    exp.Use,
    exp.Show,
    exp.Describe,
    exp.ReadCSV,
    exp.ReadParquet,
)
_WRITE_LEAD_KEYWORDS: frozenset[str] = frozenset(
    "INSERT UPDATE DELETE DROP ALTER TRUNCATE CREATE REPLACE MERGE GRANT REVOKE "
    "SET LOAD COPY ATTACH DETACH PRAGMA INSTALL CALL EXEC EXECUTE "
    "EXPORT DO PREPARE DEALLOCATE BACKUP RESTORE ADMIN FLUSH KILL OPTIMIZE "
    "REPAIR IMPORT UNLOAD VACUUM".split()
)
_DANGEROUS_FUNCTIONS: frozenset[str] = frozenset(
    "sleep pg_sleep benchmark load_file sys_eval sys_exec system "
    "read_csv readcsv read_csv_auto read_parquet readparquet read_json read_json_auto "
    "read_ndjson read_ndjson_auto read_ndjson_objects read_json_objects read_text read_blob "
    "read_xlsx parquet_scan parquet_metadata parquet_schema parquet_kv_metadata "
    "parquet_file_metadata csv_scan json_scan sqlite_scan postgres_scan mysql_scan "
    "iceberg_scan iceberg_metadata iceberg_snapshots delta_scan sniff_csv st_read "
    "glob copy s3 hdfs http_get http_post getenv current_setting "
    "duckdb_secrets duckdb_settings duckdb_extensions pragma_database_list "
    "pragma_version query_table".split()
)


@dataclass(frozen=True)
class _PhysicalRef:
    alias: str
    canonical_name: str
    table_node: exp.Table
    grant: TableGrant
    spec: TableGuardrailSpec | None


@dataclass(frozen=True)
class _EquiJoinEdge:
    left_alias: str
    left_col: str
    right_alias: str
    right_col: str
    propagate_l_to_r: bool
    propagate_r_to_l: bool


@dataclass(frozen=True)
class _ScopeBinding:
    scope: Scope
    physical: dict[str, _PhysicalRef]
    virtual: dict[str, set[str] | None]
    virtual_scope_ids: dict[str, int]
    lateral_cols: frozenset[str]
    select_aliases: frozenset[str]


def _unwrap_paren(expr: exp.Expr) -> exp.Expr:
    cur = expr
    while isinstance(cur, exp.Paren):
        cur = cur.this
    return cur


def _iter_scope_nodes(root: exp.Expr) -> Iterator[exp.Expr]:
    """Yield AST nodes inside a single query scope without crossing into child scopes."""
    stack: list[exp.Expr] = list(root.iter_expressions())
    while stack:
        node = stack.pop()
        if isinstance(node, _CHILD_SCOPE_TYPES):
            continue
        yield node
        stack.extend(node.iter_expressions())


def _in_ancestor(node: exp.Expr, types: tuple[type[exp.Expr], ...]) -> bool:
    cur = node.parent
    while cur is not None and not isinstance(cur, _CHILD_SCOPE_TYPES):
        if isinstance(cur, types):
            return True
        cur = cur.parent
    return False


def _flatten_top_and(expr: exp.Expr | None) -> list[exp.Expr]:
    """Flatten ONLY top-level AND conjuncts; never descend into OR or NOT."""
    if expr is None:
        return []
    out: list[exp.Expr] = []
    stack: list[exp.Expr] = [expr]
    while stack:
        cur = _unwrap_paren(stack.pop())
        if isinstance(cur, exp.And):
            stack.append(cur.expression)
            stack.append(cur.this)
        else:
            out.append(cur)
    return out


def _table_parts(table: exp.Table) -> tuple[str, str, str, str]:
    catalog = table.catalog.strip().lower()
    db = table.db.strip().lower()
    name = table.name.strip().lower()
    fqn = ".".join(part for part in (catalog, db, name) if part)
    return catalog, db, name, fqn


def _scalar_key(val: FilterScalar) -> tuple[str, FilterScalar]:
    return (type(val).__name__, val)


def _extract_literal_scalar(expr: exp.Expr) -> FilterScalar | None:
    node = _unwrap_paren(expr)
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return str(node.this)
        if node.is_int:
            return int(node.this)
    return None


def _parse_partition_literal(expr: exp.Expr, fmt: str) -> date | None:
    node = _unwrap_paren(expr)
    if fmt == "date":
        if (
            isinstance(node, exp.Cast)
            and isinstance(node.to, exp.DataType)
            and node.to.this is exp.DataType.Type.DATE
        ):
            node = _unwrap_paren(node.this)
        if isinstance(node, exp.Literal) and node.is_string and len(str(node.this).strip()) == 10:
            try:
                return date.fromisoformat(str(node.this).strip())
            except ValueError:
                return None
        return None
    if fmt == "int_yyyymmdd" and isinstance(node, exp.Literal) and node.is_int:
        text = str(node.this).strip()
        if len(text) == 8 and text.isdigit():
            try:
                return datetime.strptime(text, "%Y%m%d").date()
            except ValueError:
                return None
    return None


def _extract_constant_time_key(expr: exp.Expr, fmt: str = "date") -> tuple[str, object] | None:
    """Return a canonical constant key for a literal date/scalar, or None for non-literals."""
    parsed = _parse_partition_literal(expr, fmt)
    if parsed is not None:
        return ("date", parsed)
    scalar = _extract_literal_scalar(expr)
    if scalar is not None:
        return _scalar_key(scalar)
    return None


def _check_tokens_on_parse_error(sql: str, dialect: str) -> None:
    """Use sqlglot's lexer to fail closed on multi-statement, write, or INTO OUTFILE errors."""
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    except TokenError:
        head = sql.lstrip().split(None, 1)
        if head and head[0].upper() in _WRITE_LEAD_KEYWORDS:
            raise FailClosedError(
                "WRITE_STATEMENT_BLOCKED",
                f"Non-read-only statement '{head[0].upper()}' is forbidden.",
            ) from None
        return
    seen_stmt = False
    after_semi = False
    for idx, tok in enumerate(tokens):
        if tok.comments and any(c.lstrip().startswith("!") for c in tok.comments):
            raise FailClosedError(
                "EXECUTABLE_COMMENT_BLOCKED",
                "Executable SQL comments (/*! ... */) are strictly prohibited.",
            )
        if tok.token_type is TokenType.SEMICOLON:
            if seen_stmt:
                after_semi = True
            continue
        if after_semi:
            raise FailClosedError(
                "MULTI_STATEMENT_BLOCKED", "Multi-statement SQL is strictly prohibited."
            )
        upper = tok.text.upper()
        if not seen_stmt:
            seen_stmt = True
            if upper in _WRITE_LEAD_KEYWORDS:
                raise FailClosedError(
                    "WRITE_STATEMENT_BLOCKED", f"Non-read-only statement '{upper}' is forbidden."
                )
        if (
            tok.token_type is not TokenType.STRING
            and tok.text.lower() in _DANGEROUS_FUNCTIONS
            and idx + 1 < len(tokens)
            and tokens[idx + 1].token_type is TokenType.L_PAREN
        ):
            raise FailClosedError(
                "DANGEROUS_FUNCTION_BLOCKED",
                f"Dangerous system or file function '{tok.text.lower()}' is forbidden.",
            )
        if tok.token_type is not TokenType.STRING and upper == "INTO" and idx + 1 < len(tokens):
            nxt = tokens[idx + 1]
            if nxt.token_type is not TokenType.STRING and nxt.text.upper() in {
                "OUTFILE",
                "DUMPFILE",
            }:
                raise FailClosedError(
                    "FILE_EXPORT_BLOCKED",
                    f"File export clause 'INTO {nxt.text.upper()}' is strictly prohibited.",
                )


def _parse_single_readonly_ast(sql: str, dialect: str) -> exp.Expr:
    """Gate 1: parse single read-only query AST and reject write nodes and dangerous functions."""
    stripped = sql.strip()
    if not stripped:
        raise RecoverableToolError("EMPTY_SQL", "SQL query must not be empty.")
    try:
        statements = sqlglot.parse(stripped, read=dialect, error_level=ErrorLevel.RAISE)
    except (ParseError, TokenError) as exc:
        _check_tokens_on_parse_error(stripped, dialect)
        raise RecoverableToolError(
            "SQL_SYNTAX_ERROR", f"SQL syntax error in dialect '{dialect}': {exc}"
        ) from exc

    non_empty = [stmt for stmt in statements if stmt is not None]
    if not non_empty:
        raise RecoverableToolError("EMPTY_SQL", "SQL query must not be empty.")
    if len(non_empty) > 1:
        raise FailClosedError(
            "MULTI_STATEMENT_BLOCKED", "Multi-statement SQL is strictly prohibited."
        )

    tree = non_empty[0]
    if not isinstance(tree, _ALLOWED_ROOT_TYPES):
        raise FailClosedError(
            "WRITE_STATEMENT_BLOCKED",
            f"Only read-only SELECT/WITH/set queries are allowed; got '{type(tree).__name__}'.",
        )
    for node in tree.walk():
        if node.comments and any(c.lstrip().startswith("!") for c in node.comments):
            raise FailClosedError(
                "EXECUTABLE_COMMENT_BLOCKED",
                "Executable SQL comments (/*! ... */) are strictly prohibited.",
            )
        if isinstance(node, _FORBIDDEN_AST_TYPES):
            raise FailClosedError(
                "FORBIDDEN_SQL_OPERATION",
                f"Forbidden SQL operation or clause '{type(node).__name__}' detected.",
            )
        if isinstance(node, exp.Func):
            names = (
                {node.name.lower()}
                if isinstance(node, exp.Anonymous)
                else {node.sql_name().lower(), node.key.lower()}
            )
            blocked = names & _DANGEROUS_FUNCTIONS
            if blocked:
                raise FailClosedError(
                    "DANGEROUS_FUNCTION_BLOCKED",
                    f"Dangerous system or file function '{sorted(blocked)[0]}' is forbidden.",
                )
    return tree


def _resolve_physical_table(alias: str, table: exp.Table, ctx: GuardrailContext) -> _PhysicalRef:
    if isinstance(table.this, exp.Func):
        raise FailClosedError(
            "TABLE_FUNCTION_BLOCKED",
            "External or table-valued function sources are not permitted as physical tables.",
        )
    catalog, db, name, fqn = _table_parts(table)
    if not name:
        raise FailClosedError("INVALID_TABLE_REFERENCE", "Unnamed table reference is forbidden.")
    if catalog in ctx.forbidden_catalogs or (not catalog and db in ctx.forbidden_catalogs):
        raise FailClosedError(
            "FORBIDDEN_CATALOG",
            f"Access to federated catalog '{catalog or db}' is strictly prohibited.",
        )

    grants = ctx.user_context.table_grants
    canonical: str | None = None
    if fqn in grants:
        canonical = fqn
    elif not catalog and db and name in grants:
        canonical = name
    elif not catalog and not db:
        matches = [k for k in grants if k.count(".") <= 1 and k.rsplit(".", 1)[-1] == name]
        if len(matches) == 1:
            canonical = matches[0]
    if canonical is None:
        raise FailClosedError("TABLE_ACCESS_DENIED", f"Unauthorized table '{fqn}'.")
    if canonical not in ctx.visible_tables and fqn not in ctx.visible_tables:
        raise RecoverableToolError(
            "NOT_IN_VIEW",
            f"Table '{canonical}' is not in the retrieved visible_tables; inspect schema first.",
            details={"table": canonical},
        )
    grant = grants[canonical]
    if not (grant.allowed_columns - grant.pii_columns):
        raise FailClosedError(
            "NO_ACCESSIBLE_COLUMNS",
            f"Table '{canonical}' has no accessible non-PII columns for this user.",
        )
    spec = (
        ctx.table_specs.get(fqn)
        or ctx.table_specs.get(canonical)
        or (ctx.table_specs.get(name) if not catalog else None)
    )
    return _PhysicalRef(alias.lower(), canonical, table, grant, spec)


def _validate_physical_column(col_name: str, phys: _PhysicalRef) -> None:
    if col_name in phys.grant.pii_columns:
        raise FailClosedError(
            "PII_COLUMN_FORBIDDEN",
            f"PII/sensitive column '{col_name}' on table '{phys.canonical_name}' is forbidden.",
            details={"table": phys.canonical_name, "column": col_name},
        )
    if col_name not in phys.grant.allowed_columns:
        raise FailClosedError(
            "COLUMN_ACCESS_DENIED",
            f"Column '{col_name}' is not authorized on table '{phys.canonical_name}'.",
            details={"table": phys.canonical_name, "column": col_name},
        )


def _iter_aggregated_value_columns(node: exp.Expr) -> Iterator[exp.Column]:
    """Yield value columns aggregated inside SUM/AVG, skipping CASE/IF boolean conditions."""
    stack: list[exp.Expr] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, _CHILD_SCOPE_TYPES):
            continue
        if isinstance(cur, exp.Column):
            yield cur
        elif isinstance(cur, exp.Case):
            for if_node in cur.args.get("ifs") or ():
                if if_node.args.get("true") is not None:
                    stack.append(if_node.args["true"])
            if cur.args.get("default") is not None:
                stack.append(cur.args["default"])
        elif isinstance(cur, exp.If):
            for branch in ("true", "false"):
                if cur.args.get(branch) is not None:
                    stack.append(cur.args[branch])
        else:
            stack.extend(cur.iter_expressions())


def _collect_join_conjuncts_for_alias(select: exp.Select, alias: str) -> list[exp.Expr]:
    result: list[exp.Expr] = []
    for join in select.args.get("joins") or ():
        if (join.side or "").upper() in {"RIGHT", "FULL"}:
            continue
        if (join.this.alias or join.this.name).lower() == alias and join.args.get("on") is not None:
            result.extend(_flatten_top_and(join.args["on"]))
    return result


class _ScopeValidator:
    """Runs Gates 2, 3, and 4 across bottom-up sqlglot scopes for a single query AST."""

    def __init__(self, tree: exp.Expr, ctx: GuardrailContext) -> None:
        self._tree = tree
        self._ctx = ctx
        self._bindings: dict[int, _ScopeBinding] = {}
        self._outputs: dict[int, set[str] | None] = {}
        self._non_add_outputs: dict[int, frozenset[str]] = {}
        self._semi_add_outputs: dict[int, dict[str, frozenset[str]]] = {}
        self.physical_by_id: dict[int, _PhysicalRef] = {}
        self._cte_ref_ids: set[int] = set()

    def validate(self) -> None:
        if build_scope(self._tree) is None:
            raise FailClosedError("SCOPE_ANALYSIS_FAILED", "Unable to build AST scope for query.")
        scopes = traverse_scope(self._tree)

        for scope in scopes:
            self._bind_scope(scope)

        accounted = set(self.physical_by_id) | self._cte_ref_ids
        for tbl in self._tree.find_all(exp.Table):
            if id(tbl) not in accounted:
                raise FailClosedError(
                    "UNHANDLED_TABLE_REFERENCE",
                    f"Unresolved table reference '{tbl.sql(dialect=self._ctx.dialect)}' rejected.",
                )

        for scope in scopes:
            if isinstance(scope.expression, (exp.Union, exp.Intersect, exp.Except)):
                self._validate_set_op_order(scope)
                if scope.set_operation_scopes:
                    merged_non: set[str] = set()
                    merged_semi: dict[str, frozenset[str]] = {}
                    for branch in scope.set_operation_scopes:
                        merged_non.update(self._non_add_outputs.get(id(branch), frozenset()))
                        for col_n, tcols in self._semi_add_outputs.get(id(branch), {}).items():
                            merged_semi[col_n] = merged_semi.get(col_n, tcols) & tcols
                    self._non_add_outputs[id(scope)] = frozenset(merged_non)
                    self._semi_add_outputs[id(scope)] = merged_semi
                continue
            binding = self._bindings.get(id(scope))
            if binding is None or not isinstance(scope.expression, exp.Select):
                continue
            select = scope.expression
            self._check_select_star(select, binding)
            self._validate_using_columns(select, binding)
            for node in _iter_scope_nodes(select):
                if isinstance(node, exp.Column) and not isinstance(node.this, exp.Star):
                    self._resolve_col_owner(node, binding)
            equi_edges = self._collect_equi_join_edges(select, binding)
            single_day = self._check_partitions(select, binding, equi_edges)
            self._check_required_filters(select, binding)
            self._check_additivity(select, binding, single_day)
            self._check_chasm_trap(binding, equi_edges)
            self._strip_wrapped_db_qualifiers(select, binding)
            non_add, semi_add = self._compute_output_additivity(select, binding, single_day)
            self._non_add_outputs[id(scope)] = non_add
            self._semi_add_outputs[id(scope)] = semi_add

    def _bind_scope(self, scope: Scope) -> None:
        expr = scope.expression
        if isinstance(expr, exp.Lateral):
            alias_node = expr.args.get("alias")
            cols = (
                {c.name.lower() for c in alias_node.columns if c.name}
                if isinstance(alias_node, exp.TableAlias)
                else set()
            )
            self._outputs[id(scope)] = cols
            return
        if isinstance(expr, (exp.Union, exp.Intersect, exp.Except)):
            if scope.set_operation_scopes:
                first_id = id(scope.set_operation_scopes[0])
                self._outputs[id(scope)] = self._outputs.get(first_id)
            return
        if not isinstance(expr, exp.Select):
            return

        physical: dict[str, _PhysicalRef] = {}
        virtual: dict[str, set[str] | None] = {}
        virtual_scope_ids: dict[str, int] = {}
        lateral_cols: set[str] = set()

        for alias, (node, source) in scope.selected_sources.items():
            alias_l = alias.lower()
            if isinstance(source, exp.Table):
                ref = self.physical_by_id.get(id(source))
                if ref is None:
                    ref = _resolve_physical_table(alias_l, source, self._ctx)
                    self.physical_by_id[id(source)] = ref
                else:
                    ref = _PhysicalRef(
                        alias_l, ref.canonical_name, ref.table_node, ref.grant, ref.spec
                    )
                physical[alias_l] = ref
            elif isinstance(source, Scope):
                if isinstance(node, exp.Table):
                    self._cte_ref_ids.add(id(node))
                out_cols = self._outputs.get(id(source))
                virtual[alias_l] = out_cols
                virtual_scope_ids[alias_l] = id(source)
                if isinstance(source.expression, exp.Lateral) and out_cols is not None:
                    lateral_cols.update(out_cols)

        for lat in expr.args.get("laterals") or ():
            alias_node = lat.args.get("alias")
            if isinstance(alias_node, exp.TableAlias):
                if alias_node.name:
                    virtual.setdefault(alias_node.name.lower(), set())
                lateral_cols.update(c.name.lower() for c in alias_node.columns if c.name)

        select_aliases = frozenset(
            p.alias.lower() for p in expr.expressions if isinstance(p, exp.Alias) and p.alias
        )
        self._bindings[id(scope)] = _ScopeBinding(
            scope, physical, virtual, virtual_scope_ids, frozenset(lateral_cols), select_aliases
        )
        out: set[str] = set()
        unknown_out = False
        for proj in expr.expressions:
            if isinstance(proj, exp.Star):
                if not virtual and not physical:
                    unknown_out = True
                    break
                for vcols in virtual.values():
                    if vcols is None:
                        unknown_out = True
                        break
                    out.update(vcols)
                if unknown_out:
                    break
                for phys in physical.values():
                    out.update(phys.grant.allowed_columns - phys.grant.pii_columns)
                out -= {e.name.lower() for e in (proj.args.get("except_") or ()) if e.name}
            elif isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                qual = proj.table.lower()
                if qual in virtual:
                    vcols = virtual[qual]
                    if vcols is None:
                        unknown_out = True
                        break
                    out.update(vcols)
                elif qual in physical:
                    out.update(
                        physical[qual].grant.allowed_columns - physical[qual].grant.pii_columns
                    )
                else:
                    unknown_out = True
                    break
            elif proj.alias_or_name:
                out.add(proj.alias_or_name.lower())
        self._outputs[id(scope)] = None if unknown_out else out

    def _lookup_outer_unqualified(
        self, col_name: str, binding: _ScopeBinding
    ) -> tuple[_PhysicalRef | None, bool]:
        parent = binding.scope.parent
        while parent is not None:
            outer = self._bindings.get(id(parent))
            if outer is not None:
                for phys in outer.physical.values():
                    if col_name in phys.grant.pii_columns:
                        _validate_physical_column(col_name, phys)
                matches = [
                    p for p in outer.physical.values() if col_name in p.grant.allowed_columns
                ]
                if len(matches) == 1:
                    return matches[0], True
                if any(cols is None or col_name in cols for cols in outer.virtual.values()):
                    return None, True
            parent = parent.parent
        return None, False

    def _resolve_col_owner(
        self, col: exp.Column, binding: _ScopeBinding, *, allow_select_alias: bool = True
    ) -> tuple[_PhysicalRef | None, str | None]:
        """Validate a column and return (physical_ref_if_any, local_source_alias_if_any)."""
        col_name = col.name.lower()
        qual = col.table.lower()
        if qual:
            cur: _ScopeBinding | None = binding
            while cur is not None:
                if qual in cur.physical:
                    _validate_physical_column(col_name, cur.physical[qual])
                    return cur.physical[qual], (qual if cur is binding else None)
                if qual in cur.virtual:
                    return None, (qual if cur is binding else None)
                cur = self._bindings.get(id(cur.scope.parent)) if cur.scope.parent else None
            raise RecoverableToolError(
                "UNKNOWN_TABLE_ALIAS", f"Unknown table alias '{qual}' for column '{col_name}'."
            )

        if (
            allow_select_alias
            and col_name in binding.select_aliases
            and _in_ancestor(col, _ALIAS_CLAUSES)
            and not _in_ancestor(col, (exp.AggFunc,))
        ):
            return None, None
        if col_name in binding.lateral_cols:
            return None, None

        phys_list = list(binding.physical.values())
        if not phys_list:
            matched_virt = [a for a, cs in binding.virtual.items() if cs is None or col_name in cs]
            if matched_virt:
                return None, (matched_virt[0] if len(matched_virt) == 1 else None)
            outer_phys, found_outer = self._lookup_outer_unqualified(col_name, binding)
            if found_outer:
                return outer_phys, None
            raise FailClosedError(
                "COLUMN_ACCESS_DENIED",
                f"Column '{col_name}' is not authorized or available in scope.",
                details={"column": col_name},
            )

        for phys in phys_list:
            if col_name in phys.grant.pii_columns:
                _validate_physical_column(col_name, phys)

        matched_phys = [p for p in phys_list if col_name in p.grant.allowed_columns]
        matched_virt = [a for a, cs in binding.virtual.items() if cs is None or col_name in cs]
        total = len(matched_phys) + len(matched_virt)
        if total == 0:
            outer_phys, found_outer = self._lookup_outer_unqualified(col_name, binding)
            if found_outer:
                return outer_phys, None
            if len(phys_list) == 1:
                _validate_physical_column(col_name, phys_list[0])
            raise FailClosedError(
                "COLUMN_ACCESS_DENIED",
                f"Column '{col_name}' is not authorized in any referenced physical table.",
                details={"column": col_name},
            )
        if total > 1:
            raise RecoverableToolError(
                "AMBIGUOUS_COLUMN",
                f"Column '{col_name}' is ambiguous across multiple tables; add an explicit alias.",
                details={"column": col_name},
            )
        if matched_phys:
            return matched_phys[0], matched_phys[0].alias
        return None, matched_virt[0]

    def _resolve_col(
        self, col: exp.Column, binding: _ScopeBinding, *, allow_select_alias: bool = True
    ) -> _PhysicalRef | None:
        return self._resolve_col_owner(col, binding, allow_select_alias=allow_select_alias)[0]

    def _is_bare_col_for_alias(
        self, expr: exp.Expr, col_name: str, target_alias: str, binding: _ScopeBinding
    ) -> bool:
        node = _unwrap_paren(expr)
        if not isinstance(node, exp.Column) or node.name.lower() != col_name:
            return False
        _, owner = self._resolve_col_owner(node, binding, allow_select_alias=False)
        return owner == target_alias

    def _is_bare_col(
        self, expr: exp.Expr, col_name: str, phys: _PhysicalRef, binding: _ScopeBinding
    ) -> bool:
        return self._is_bare_col_for_alias(expr, col_name, phys.alias, binding)

    def _match_binary_col_for_alias(
        self, pred: exp.Binary, col_name: str, target_alias: str, binding: _ScopeBinding
    ) -> tuple[exp.Expr | None, bool]:
        if self._is_bare_col_for_alias(pred.this, col_name, target_alias, binding):
            return pred.expression, True
        if self._is_bare_col_for_alias(pred.expression, col_name, target_alias, binding):
            return pred.this, False
        return None, False

    def _match_binary_col(
        self, pred: exp.Binary, col_name: str, phys: _PhysicalRef, binding: _ScopeBinding
    ) -> tuple[exp.Expr | None, bool]:
        """Return (other_operand, col_on_left) if one side is bare col_name of phys."""
        return self._match_binary_col_for_alias(pred, col_name, phys.alias, binding)

    def _check_select_star(self, select: exp.Select, binding: _ScopeBinding) -> None:
        if not binding.physical:
            return
        for proj in select.expressions:
            if isinstance(proj, exp.Star):
                raise RecoverableToolError(
                    "SELECT_STAR_FORBIDDEN",
                    "SELECT * is not allowed on physical tables; list authorized columns.",
                )
            if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                qual = proj.table.lower()
                if not qual or qual in binding.physical:
                    raise RecoverableToolError(
                        "SELECT_STAR_FORBIDDEN",
                        f"SELECT {qual or ''}.* is not allowed on physical tables; "
                        "list authorized columns.",
                    )

    def _validate_using_columns(self, select: exp.Select, binding: _ScopeBinding) -> None:
        from_expr = select.args.get("from_")
        left_aliases = (
            [(from_expr.this.alias or from_expr.this.name).lower()]
            if from_expr is not None and from_expr.this is not None
            else []
        )
        for join in select.args.get("joins") or ():
            join_alias = (join.this.alias or join.this.name).lower()
            for ident in join.args.get("using") or ():
                col_name = ident.name.lower()
                if join_alias in binding.physical:
                    _validate_physical_column(col_name, binding.physical[join_alias])
                left_phys = [binding.physical[a] for a in left_aliases if a in binding.physical]
                for phys in left_phys:
                    if col_name in phys.grant.pii_columns:
                        _validate_physical_column(col_name, phys)
                if (
                    left_phys
                    and not any(col_name in p.grant.allowed_columns for p in left_phys)
                    and not any(a in binding.virtual for a in left_aliases)
                ):
                    _validate_physical_column(col_name, left_phys[0])
            left_aliases.append(join_alias)

    def _validate_set_op_order(self, set_scope: Scope) -> None:
        order = set_scope.expression.args.get("order")
        if order is None:
            return
        allowed_outputs = self._outputs.get(id(set_scope))
        branch_phys = [
            phys
            for branch in set_scope.set_operation_scopes
            if (b := self._bindings.get(id(branch))) is not None
            for phys in b.physical.values()
        ]
        for col in order.find_all(exp.Column):
            col_name = col.name.lower()
            if allowed_outputs is not None and col_name in allowed_outputs:
                continue
            for phys in branch_phys:
                if col_name in phys.grant.pii_columns or col_name not in phys.grant.allowed_columns:
                    _validate_physical_column(col_name, phys)
            if allowed_outputs is not None:
                raise FailClosedError(
                    "COLUMN_ACCESS_DENIED",
                    f"ORDER BY column '{col_name}' is not in the set query output.",
                )

    def _collect_equi_join_edges(
        self, select: exp.Select, binding: _ScopeBinding
    ) -> list[_EquiJoinEdge]:
        edges: list[_EquiJoinEdge] = []

        def add_eq_preds(preds: list[exp.Expr], join_side: str, join_alias: str | None) -> None:
            for pred in preds:
                if not isinstance(pred, exp.EQ):
                    continue
                lhs, rhs = _unwrap_paren(pred.this), _unwrap_paren(pred.expression)
                if not isinstance(lhs, exp.Column) or not isinstance(rhs, exp.Column):
                    continue
                lp = self._resolve_col(lhs, binding, allow_select_alias=False)
                rp = self._resolve_col(rhs, binding, allow_select_alias=False)
                if lp is None or rp is None or lp.alias == rp.alias:
                    continue
                if join_side in {"", "INNER"}:
                    l2r, r2l = True, True
                elif join_side == "LEFT":
                    l2r = rp.alias == join_alias
                    r2l = lp.alias == join_alias
                elif join_side == "RIGHT":
                    l2r = lp.alias == join_alias
                    r2l = rp.alias == join_alias
                else:
                    l2r, r2l = False, False
                edges.append(
                    _EquiJoinEdge(lp.alias, lhs.name.lower(), rp.alias, rhs.name.lower(), l2r, r2l)
                )

        if select.args.get("where") is not None:
            add_eq_preds(_flatten_top_and(select.args["where"].this), "", None)

        from_expr = select.args.get("from_")
        left_aliases = (
            [(from_expr.this.alias or from_expr.this.name).lower()]
            if from_expr is not None and from_expr.this is not None
            else []
        )
        for join in select.args.get("joins") or ():
            join_alias = (join.this.alias or join.this.name).lower()
            side = (join.side or "").upper()
            if join.args.get("on") is not None:
                add_eq_preds(_flatten_top_and(join.args["on"]), side, join_alias)
            for ident in join.args.get("using") or ():
                col_name = ident.name.lower()
                l2r = side in {"", "INNER", "LEFT"}
                r2l = side in {"", "INNER", "RIGHT"}
                for la in left_aliases:
                    if la != join_alias:
                        edges.append(_EquiJoinEdge(la, col_name, join_alias, col_name, l2r, r2l))
            left_aliases.append(join_alias)
        return edges

    def _extract_date_bounds(
        self,
        conjuncts: list[exp.Expr],
        col_name: str,
        fmt: str,
        phys: _PhysicalRef,
        b: _ScopeBinding,
    ) -> tuple[date | None, date | None]:
        low: date | None = None
        high: date | None = None

        def tighten(lo: date | None, hi: date | None) -> None:
            nonlocal low, high
            if lo is not None:
                low = lo if low is None else max(low, lo)
            if hi is not None:
                high = hi if high is None else min(high, hi)

        for pred in conjuncts:
            if isinstance(pred, exp.EQ):
                other, _ = self._match_binary_col(pred, col_name, phys, b)
                if other is not None and (val := _parse_partition_literal(other, fmt)) is not None:
                    tighten(val, val)
            elif isinstance(pred, exp.Between) and self._is_bare_col(pred.this, col_name, phys, b):
                lo = _parse_partition_literal(pred.args["low"], fmt)
                hi = _parse_partition_literal(pred.args["high"], fmt)
                if lo is not None and hi is not None:
                    tighten(lo, hi)
            elif (
                isinstance(pred, exp.In)
                and pred.expressions
                and not pred.args.get("query")
                and self._is_bare_col(pred.this, col_name, phys, b)
            ):
                parsed = [_parse_partition_literal(item, fmt) for item in pred.expressions]
                if all(item is not None for item in parsed):
                    dates = [d for d in parsed if d is not None]
                    tighten(min(dates), max(dates))
            elif isinstance(pred, (exp.GTE, exp.GT, exp.LTE, exp.LT)):
                other, on_left = self._match_binary_col(pred, col_name, phys, b)
                if other is None or (val := _parse_partition_literal(other, fmt)) is None:
                    continue
                is_lower = (
                    isinstance(pred, (exp.GTE, exp.GT))
                    if on_left
                    else isinstance(pred, (exp.LTE, exp.LT))
                )
                strict = isinstance(pred, (exp.GT, exp.LT))
                if is_lower:
                    tighten(val + timedelta(days=1) if strict else val, None)
                else:
                    tighten(None, val - timedelta(days=1) if strict else val)
        return low, high

    def _check_partitions(
        self,
        select: exp.Select,
        binding: _ScopeBinding,
        equi_edges: list[_EquiJoinEdge],
    ) -> dict[str, bool]:
        where_expr = select.args["where"].this if select.args.get("where") else None
        where_conjuncts = _flatten_top_and(where_expr)
        bounds: dict[str, tuple[date | None, date | None]] = {}
        for alias, phys in binding.physical.items():
            if phys.spec is None or phys.spec.partition_column is None:
                continue
            conjuncts = [*where_conjuncts, *_collect_join_conjuncts_for_alias(select, alias)]
            bounds[alias] = self._extract_date_bounds(
                conjuncts, phys.spec.partition_column, phys.spec.partition_format, phys, binding
            )

        def intersect(
            cur: tuple[date | None, date | None], inc: tuple[date | None, date | None]
        ) -> tuple[date | None, date | None]:
            c_lo, c_hi = cur
            i_lo, i_hi = inc
            lo = c_lo if i_lo is None else (i_lo if c_lo is None else max(c_lo, i_lo))
            hi = c_hi if i_hi is None else (i_hi if c_hi is None else min(c_hi, i_hi))
            return lo, hi

        changed = True
        while changed:
            changed = False
            for edge in equi_edges:
                ap = binding.physical.get(edge.left_alias)
                bp = binding.physical.get(edge.right_alias)
                if (
                    ap is None
                    or bp is None
                    or ap.spec is None
                    or bp.spec is None
                    or ap.spec.partition_column != edge.left_col
                    or bp.spec.partition_column != edge.right_col
                    or ap.spec.partition_format != bp.spec.partition_format
                ):
                    continue
                a_bounds = bounds.get(edge.left_alias, (None, None))
                b_bounds = bounds.get(edge.right_alias, (None, None))
                if edge.propagate_l_to_r:
                    new_b = intersect(b_bounds, a_bounds)
                    if new_b != b_bounds:
                        bounds[edge.right_alias] = new_b
                        b_bounds = new_b
                        changed = True
                if edge.propagate_r_to_l:
                    new_a = intersect(a_bounds, b_bounds)
                    if new_a != a_bounds:
                        bounds[edge.left_alias] = new_a
                        changed = True

        single_day: dict[str, bool] = {}
        for alias, phys in binding.physical.items():
            if phys.spec is None or phys.spec.partition_column is None:
                continue
            pcol = phys.spec.partition_column
            lo, hi = bounds.get(alias, (None, None))
            if lo is None or hi is None:
                if lo is not None or hi is not None:
                    raise RecoverableToolError(
                        "INCOMPLETE_PARTITION_RANGE",
                        f"Partition column '{pcol}' on '{phys.canonical_name}' requires both "
                        "lower and upper bounds (e.g. BETWEEN).",
                    )
                if where_expr is not None:
                    for node in _iter_scope_nodes(select.args["where"]):
                        if isinstance(node, exp.Column) and self._is_bare_col(
                            node, pcol, phys, binding
                        ):
                            if _in_ancestor(node, (exp.Or, exp.Not)):
                                raise RecoverableToolError(
                                    "PARTITION_FILTER_IN_OR_OR_NOT",
                                    f"Partition column '{pcol}' on '{phys.canonical_name}' cannot "
                                    "be inside OR/NOT; use a top-level AND bare-column range.",
                                )
                            if _in_ancestor(node, (exp.Func, exp.Cast)):
                                raise RecoverableToolError(
                                    "PARTITION_FUNCTION_FORBIDDEN",
                                    f"Do not wrap partition column '{pcol}' on "
                                    f"'{phys.canonical_name}' in functions/casts; rewrite as a "
                                    "bare-column BETWEEN/comparison range.",
                                )
                raise RecoverableToolError(
                    "MISSING_PARTITION_FILTER",
                    f"Table '{phys.canonical_name}' requires a top-level AND bare-column range "
                    f"predicate on partition column '{pcol}'.",
                )
            if lo > hi:
                raise RecoverableToolError(
                    "INVALID_PARTITION_RANGE",
                    f"Partition range on '{phys.canonical_name}.{pcol}' is inverted ({lo} > {hi}).",
                )
            span_days = (hi - lo).days + 1
            if (
                phys.spec.max_partition_span_days is not None
                and span_days > phys.spec.max_partition_span_days
            ):
                raise RecoverableToolError(
                    "PARTITION_SPAN_EXCEEDED",
                    f"Partition span of {span_days} days on '{phys.canonical_name}.{pcol}' "
                    f"exceeds max allowed {phys.spec.max_partition_span_days} days.",
                    details={
                        "table": phys.canonical_name,
                        "span_days": span_days,
                        "max_partition_span_days": phys.spec.max_partition_span_days,
                    },
                )
            single_day[alias] = span_days == 1
        return single_day

    def _check_required_filters(self, select: exp.Select, binding: _ScopeBinding) -> None:
        where_conjuncts = _flatten_top_and(
            select.args["where"].this if select.args.get("where") else None
        )
        for alias, phys in binding.physical.items():
            if phys.spec is None or not phys.spec.required_filters:
                continue
            conjuncts = [*where_conjuncts, *_collect_join_conjuncts_for_alias(select, alias)]
            for rf in phys.spec.required_filters:
                allowed = {_scalar_key(v) for v in rf.values}
                satisfied = False
                for pred in conjuncts:
                    if isinstance(pred, exp.EQ):
                        other, _ = self._match_binary_col(pred, rf.column, phys, binding)
                        if (
                            other is not None
                            and (val := _extract_literal_scalar(other)) is not None
                            and _scalar_key(val) in allowed
                        ):
                            satisfied = True
                            break
                    elif (
                        isinstance(pred, exp.In)
                        and pred.expressions
                        and not pred.args.get("query")
                        and self._is_bare_col(pred.this, rf.column, phys, binding)
                    ):
                        vals = [_extract_literal_scalar(it) for it in pred.expressions]
                        if all(v is not None for v in vals):
                            keys = {_scalar_key(v) for v in vals if v is not None}
                            if keys and keys <= allowed:
                                satisfied = True
                                break
                if not satisfied:
                    raise RecoverableToolError(
                        "MISSING_REQUIRED_FILTER",
                        f"Table '{phys.canonical_name}' requires a top-level AND filter on "
                        f"'{rf.column}' matching {rf.values!r}.",
                        details={"table": phys.canonical_name, "column": rf.column},
                    )

    def _grouped_bare_columns(
        self, select: exp.Select, binding: _ScopeBinding
    ) -> set[tuple[str, str]]:
        group = select.args.get("group")
        if group is None:
            return set()
        alias_map = {
            p.alias.lower(): p.this
            for p in select.expressions
            if isinstance(p, exp.Alias) and p.alias
        }
        grouped: set[tuple[str, str]] = set()
        for expr in group.expressions:
            target = _unwrap_paren(expr)
            if isinstance(target, exp.Literal) and target.is_int:
                pos = int(target.this)
                if 1 <= pos <= len(select.expressions):
                    proj = select.expressions[pos - 1]
                    target = _unwrap_paren(proj.this if isinstance(proj, exp.Alias) else proj)
            elif (
                isinstance(target, exp.Column)
                and not target.table
                and target.name.lower() in alias_map
            ):
                target = _unwrap_paren(alias_map[target.name.lower()])
            if isinstance(target, exp.Column):
                _, owner = self._resolve_col_owner(target, binding, allow_select_alias=False)
                if owner is not None:
                    grouped.add((owner, target.name.lower()))
        return grouped

    def _is_single_time_value_alias(
        self,
        select: exp.Select,
        col_name: str,
        target_alias: str,
        binding: _ScopeBinding,
        fmt: str = "date",
    ) -> bool:
        conjuncts = [
            *_flatten_top_and(select.args["where"].this if select.args.get("where") else None),
            *_collect_join_conjuncts_for_alias(select, target_alias),
        ]
        for pred in conjuncts:
            if isinstance(pred, exp.EQ):
                other, _ = self._match_binary_col_for_alias(pred, col_name, target_alias, binding)
                if other is not None and _extract_constant_time_key(other, fmt) is not None:
                    return True
            if (
                isinstance(pred, exp.In)
                and len(pred.expressions) == 1
                and not pred.args.get("query")
                and self._is_bare_col_for_alias(pred.this, col_name, target_alias, binding)
                and _extract_constant_time_key(pred.expressions[0], fmt) is not None
            ):
                return True
            if isinstance(pred, exp.Between) and self._is_bare_col_for_alias(
                pred.this, col_name, target_alias, binding
            ):
                lo = _extract_constant_time_key(pred.args["low"], fmt)
                hi = _extract_constant_time_key(pred.args["high"], fmt)
                if lo is not None and hi is not None and lo == hi:
                    return True
        return False

    def _source_semi_time_cols(
        self,
        select: exp.Select,
        phys: _PhysicalRef | None,
        owner: str | None,
        col_name: str,
        binding: _ScopeBinding,
        single_day: dict[str, bool],
    ) -> tuple[bool, frozenset[str], str]:
        """Return (is_multi_day_semi, time_cols, fmt) for a column from physical or virtual src."""
        if phys is not None:
            if (
                phys.spec is None
                or phys.spec.column_additivity.get(col_name) is not Additivity.SEMI_ADDITIVE
            ):
                return False, frozenset(), "date"
            tcols = set(phys.spec.time_columns)
            if phys.spec.partition_column:
                tcols.add(phys.spec.partition_column)
            fmt = phys.spec.partition_format
            single_pt = single_day.get(phys.alias, False) or any(
                self._is_single_time_value_alias(select, tc, phys.alias, binding, fmt)
                for tc in tcols
            )
            return (not single_pt), frozenset(tcols), fmt
        if owner is not None and owner in binding.virtual_scope_ids:
            sid = binding.virtual_scope_ids[owner]
            semi_map = self._semi_add_outputs.get(sid, {})
            if col_name not in semi_map:
                return False, frozenset(), "date"
            tcols_v = semi_map[col_name]
            single_pt = any(
                self._is_single_time_value_alias(select, tc, owner, binding) for tc in tcols_v
            )
            return (not single_pt), tcols_v, "date"
        return False, frozenset(), "date"

    def _is_virtual_non_additive(
        self, col_name: str, owner: str | None, binding: _ScopeBinding
    ) -> bool:
        if owner is not None and owner in binding.virtual_scope_ids:
            sid = binding.virtual_scope_ids[owner]
            return col_name in self._non_add_outputs.get(sid, frozenset())
        return False

    def _compute_output_additivity(
        self, select: exp.Select, binding: _ScopeBinding, single_day: dict[str, bool]
    ) -> tuple[frozenset[str], dict[str, frozenset[str]]]:
        """Compute non-additive and multi-day semi-additive output columns for downstream CTEs."""
        projected_by_src: dict[tuple[str, str], set[str]] = {}
        for proj in select.expressions:
            if isinstance(proj, exp.Star):
                excluded = {e.name.lower() for e in (proj.args.get("except_") or ()) if e.name}
                for va, cols in binding.virtual.items():
                    for c in cols or ():
                        if c not in excluded:
                            projected_by_src.setdefault((va, c), set()).add(c)
            elif isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                qual = proj.table.lower()
                for c in binding.virtual.get(qual) or ():
                    projected_by_src.setdefault((qual, c), set()).add(c)
            else:
                inner = _unwrap_paren(proj.this if isinstance(proj, exp.Alias) else proj)
                out_name = proj.alias_or_name.lower() if proj.alias_or_name else ""
                if out_name and isinstance(inner, exp.Column):
                    _, owner = self._resolve_col_owner(inner, binding, allow_select_alias=False)
                    if owner is not None:
                        projected_by_src.setdefault((owner, inner.name.lower()), set()).add(
                            out_name
                        )

        def map_time_cols(src_alias: str, src_tcols: frozenset[str]) -> frozenset[str]:
            mapped: set[str] = set()
            for tc in src_tcols:
                mapped.update(projected_by_src.get((src_alias, tc), set()))
            return frozenset(mapped)

        non_add: set[str] = set()
        semi_add: dict[str, frozenset[str]] = {}

        def propagate_virtual_star(va: str, excluded: set[str]) -> None:
            sid = binding.virtual_scope_ids.get(va)
            if sid is None:
                return
            for col_n in self._non_add_outputs.get(sid, frozenset()):
                if col_n not in excluded:
                    non_add.add(col_n)
            for col_n, tcols in self._semi_add_outputs.get(sid, {}).items():
                if col_n in excluded:
                    continue
                single_pt = any(
                    self._is_single_time_value_alias(select, tc, va, binding) for tc in tcols
                )
                if not single_pt:
                    semi_add[col_n] = map_time_cols(va, tcols)

        for proj in select.expressions:
            if isinstance(proj, exp.Star):
                excluded = {e.name.lower() for e in (proj.args.get("except_") or ()) if e.name}
                for va in binding.virtual_scope_ids:
                    propagate_virtual_star(va, excluded)
                continue
            if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                propagate_virtual_star(proj.table.lower(), set())
                continue
            inner = _unwrap_paren(proj.this if isinstance(proj, exp.Alias) else proj)
            out_name = proj.alias_or_name.lower() if proj.alias_or_name else ""
            if not out_name:
                continue
            has_other_agg = any(
                isinstance(n, exp.AggFunc) and not isinstance(n, exp.Sum)
                for n in (inner, *_iter_scope_nodes(inner))
            )
            if has_other_agg:
                continue
            for col in _iter_aggregated_value_columns(inner):
                phys, owner = self._resolve_col_owner(col, binding, allow_select_alias=False)
                col_l = col.name.lower()
                if (
                    phys is not None
                    and phys.spec is not None
                    and phys.spec.column_additivity.get(col_l) is Additivity.NON_ADDITIVE
                ) or (phys is None and self._is_virtual_non_additive(col_l, owner, binding)):
                    non_add.add(out_name)
                is_semi, src_tcols, _ = self._source_semi_time_cols(
                    select, phys, owner, col_l, binding, single_day
                )
                if is_semi and owner is not None:
                    mapped_tc = map_time_cols(owner, src_tcols)
                    semi_add[out_name] = (
                        semi_add[out_name] & mapped_tc if out_name in semi_add else mapped_tc
                    )
        return frozenset(non_add), semi_add

    def _check_additivity(
        self, select: exp.Select, binding: _ScopeBinding, single_day: dict[str, bool]
    ) -> None:
        grouped = self._grouped_bare_columns(select, binding)
        for node in _iter_scope_nodes(select):
            if not isinstance(node, (exp.Avg, exp.Sum)):
                continue
            for arg in node.iter_expressions():
                for col in _iter_aggregated_value_columns(arg):
                    phys, owner = self._resolve_col_owner(col, binding, allow_select_alias=False)
                    col_name = col.name.lower()
                    is_non_add = (
                        phys is not None
                        and phys.spec is not None
                        and phys.spec.column_additivity.get(col_name) is Additivity.NON_ADDITIVE
                    ) or (phys is None and self._is_virtual_non_additive(col_name, owner, binding))
                    if is_non_add:
                        label = (
                            f"{phys.canonical_name}.{col_name}" if phys is not None else col_name
                        )
                        raise RecoverableToolError(
                            "NON_ADDITIVE_AGGREGATION",
                            f"Cannot apply {node.sql_name().upper()}() to non-additive column "
                            f"'{label}'; aggregate numerator and denominator separately.",
                            details={"column": col_name},
                        )
                    if isinstance(node, exp.Sum):
                        is_multi_semi, time_cols, _ = self._source_semi_time_cols(
                            select, phys, owner, col_name, binding, single_day
                        )
                        if is_multi_semi:
                            grouped_by_time = owner is not None and any(
                                (owner, tc) in grouped for tc in time_cols
                            )
                            if not grouped_by_time:
                                label = (
                                    f"{phys.canonical_name}.{col_name}"
                                    if phys is not None
                                    else col_name
                                )
                                raise RecoverableToolError(
                                    "SEMI_ADDITIVE_SUM_FORBIDDEN",
                                    f"Cannot SUM() semi-additive snapshot column '{label}' "
                                    "across multiple time points without GROUP BY on its "
                                    "time/partition column.",
                                    details={"column": col_name},
                                )

    def _check_chasm_trap(self, binding: _ScopeBinding, equi_edges: list[_EquiJoinEdge]) -> None:
        facts: dict[str, tuple[_PhysicalRef, TableGuardrailSpec]] = {
            alias: (phys, phys.spec)
            for alias, phys in binding.physical.items()
            if phys.spec is not None and phys.spec.table_role == "fact"
        }
        if len(facts) < 2:
            return
        matched: dict[tuple[str, str], set[str]] = {}
        for edge in equi_edges:
            if (
                edge.left_alias in facts
                and edge.right_alias in facts
                and edge.left_alias != edge.right_alias
            ):
                matched.setdefault((edge.left_alias, edge.right_alias), set()).add(edge.left_col)
                matched.setdefault((edge.right_alias, edge.left_alias), set()).add(edge.right_col)

        adj: dict[str, set[str]] = {alias: set() for alias in facts}
        fact_list = sorted(facts)
        for idx, la in enumerate(fact_list):
            l_pk = set(facts[la][1].primary_key)
            for ra in fact_list[idx + 1 :]:
                r_pk = set(facts[ra][1].primary_key)
                if (
                    l_pk
                    and r_pk
                    and l_pk <= matched.get((la, ra), set())
                    and r_pk <= matched.get((ra, la), set())
                ):
                    adj[la].add(ra)
                    adj[ra].add(la)

        visited: set[str] = set()
        stack = [fact_list[0]]
        while stack:
            cur = stack.pop()
            if cur not in visited:
                visited.add(cur)
                stack.extend(adj[cur] - visited)
        if len(visited) != len(facts):
            names = sorted(facts[a][0].canonical_name for a in facts)
            raise RecoverableToolError(
                "CHASM_TRAP_FANOUT",
                f"Direct JOIN across fact tables ({', '.join(names)}) risks fan-out inflation "
                "because join keys do not cover full non-empty primary keys on both sides; "
                "pre-aggregate in separate CTEs or deduplicate on bridge keys first.",
                details={"fact_tables": names},
            )

    def _strip_wrapped_db_qualifiers(self, select: exp.Select, binding: _ScopeBinding) -> None:
        wrapped = {
            (p.table_node.db.lower(), p.table_node.name.lower())
            for p in binding.physical.values()
            if not p.table_node.alias and p.table_node.db
        }
        if not wrapped:
            return
        for node in _iter_scope_nodes(select):
            if isinstance(node, exp.Column) and node.db:
                if (node.db.lower(), node.table.lower()) in wrapped:
                    node.set("db", None)
                    node.set("catalog", None)


def _scalar_to_expr(value: FilterScalar) -> exp.Expr:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, int):
        return exp.Literal.number(value)
    return exp.Literal.string(value)


def _row_filter_to_expr(rf: RowFilter) -> exp.Expr:
    col = exp.column(rf.column)
    if rf.op == "eq":
        return exp.EQ(this=col, expression=_scalar_to_expr(rf.values[0]))
    return exp.In(this=col, expressions=[_scalar_to_expr(v) for v in rf.values])


def _wrap_physical_table(phys: _PhysicalRef) -> exp.Subquery:
    orig = phys.table_node
    inner_table = exp.Table(
        this=orig.this.copy(),
        db=orig.args["db"].copy() if orig.args.get("db") is not None else None,
        catalog=orig.args["catalog"].copy() if orig.args.get("catalog") is not None else None,
    )
    safe_cols = sorted(phys.grant.allowed_columns - phys.grant.pii_columns)
    where_clause = (
        exp.Where(this=exp.and_(*(_row_filter_to_expr(rf) for rf in phys.grant.row_filters)))
        if phys.grant.row_filters
        else None
    )
    inner_select = exp.Select(
        expressions=[exp.column(c) for c in safe_cols],
        from_=exp.From(this=inner_table),
        where=where_clause,
    )
    subquery = exp.Subquery(
        this=inner_select,
        alias=exp.TableAlias(this=exp.to_identifier(orig.alias or orig.name)),
    )
    if orig.args.get("laterals"):
        subquery.set("laterals", [lat.copy() for lat in orig.args["laterals"]])
    return subquery


def validate_and_rewrite_sql(sql: str, ctx: GuardrailContext) -> GuardrailResult:
    """Validate SQL through all 4 AST guardrail gates and apply subquery-wrapped RLS."""
    tree = _parse_single_readonly_ast(sql, ctx.dialect)
    normalized_input_sql = tree.sql(dialect=ctx.dialect, comments=False)

    validator = _ScopeValidator(tree, ctx)
    validator.validate()

    for phys in validator.physical_by_id.values():
        phys.table_node.replace(_wrap_physical_table(phys))

    safe_sql = tree.sql(dialect=ctx.dialect, comments=False)
    referenced = tuple(sorted({p.canonical_name for p in validator.physical_by_id.values()}))
    rewritten_rls = any(bool(p.grant.row_filters) for p in validator.physical_by_id.values())
    cache_key = build_sql_cache_key(
        normalized_input_sql, ctx.user_context.rls_policy_hash, ctx.semantic_version
    )
    return GuardrailResult(
        safe_sql=safe_sql,
        referenced_tables=referenced,
        rewritten_rls=rewritten_rls,
        cache_key=cache_key,
    )


def validate_cached_sql(entry: SqlCacheEntry, ctx: GuardrailContext) -> GuardrailResult:
    """Re-verify policy/version/key binding and run full AST guardrails on cached SQL."""
    if entry.dialect != ctx.dialect:
        raise FailClosedError(
            "SQL_CACHE_DIALECT_MISMATCH",
            f"Cached SQL dialect '{entry.dialect}' does not match '{ctx.dialect}'.",
        )
    if entry.rls_policy_hash != ctx.user_context.rls_policy_hash:
        raise FailClosedError(
            "SQL_CACHE_POLICY_MISMATCH",
            "Cached SQL RLS policy hash does not match current UserContext.",
        )
    if entry.semantic_version != ctx.semantic_version:
        raise FailClosedError(
            "SQL_CACHE_VERSION_MISMATCH",
            "Cached SQL semantic version does not match current GuardrailContext.",
        )
    result = validate_and_rewrite_sql(entry.sql, ctx)
    raw_key = build_sql_cache_key(entry.sql, ctx.user_context.rls_policy_hash, ctx.semantic_version)
    if entry.cache_key not in {result.cache_key, raw_key}:
        raise FailClosedError(
            "SQL_CACHE_KEY_MISMATCH", "Cached SQL key integrity verification failed."
        )
    return result


def validate_duckdb_sql(sql: str, allowed_obj_ids: frozenset[str]) -> str:
    """Validate read-only DuckDB SQL against whitelisted DataObject IDs and block file I/O."""
    tree = _parse_single_readonly_ast(sql, "duckdb")
    if build_scope(tree) is None:
        raise FailClosedError("SCOPE_ANALYSIS_FAILED", "Unable to build AST scope for DuckDB SQL.")

    allowed_lower = {oid.strip().lower() for oid in allowed_obj_ids}
    seen_tables: set[int] = set()
    seen_cte_refs: set[int] = set()
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        for _, (node, source) in scope.selected_sources.items():
            if isinstance(source, Scope):
                if isinstance(node, exp.Table):
                    seen_cte_refs.add(id(node))
                continue
            if not isinstance(source, exp.Table):
                continue
            seen_tables.add(id(source))
            if isinstance(source.this, exp.Func):
                raise FailClosedError(
                    "EXTERNAL_FILE_ACCESS_BLOCKED",
                    "Table-valued functions are not allowed in DuckDB object queries.",
                )
            raw_name = source.name
            if (
                isinstance(source.this, exp.Literal)
                or "/" in raw_name
                or "\\" in raw_name
                or "." in raw_name
            ):
                raise FailClosedError(
                    "EXTERNAL_FILE_ACCESS_BLOCKED",
                    f"Direct file path reference '{raw_name}' is prohibited in DuckDB SQL.",
                )
            catalog, db, name, fqn = _table_parts(source)
            if catalog or db or name not in allowed_lower:
                raise RecoverableToolError(
                    "UNKNOWN_DUCKDB_OBJECT",
                    f"DuckDB query references unregistered object '{fqn}'; "
                    f"allowed objects: {sorted(allowed_lower)}.",
                    details={"table": fqn, "allowed_obj_ids": sorted(allowed_lower)},
                )

    accounted = seen_tables | seen_cte_refs
    for tbl in tree.find_all(exp.Table):
        if id(tbl) not in accounted:
            raise FailClosedError(
                "UNHANDLED_TABLE_REFERENCE",
                f"Unresolved DuckDB table reference '{tbl.sql(dialect='duckdb')}' rejected.",
            )
    return tree.sql(dialect="duckdb", comments=False)
