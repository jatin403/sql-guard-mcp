"""Individual AST guardrail rule implementations and result schema."""

from __future__ import annotations

from collections.abc import Sequence
from fnmatch import fnmatchcase

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import Dialect, TokenType, exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import build_scope

from sql_guard_mcp.guardrails.exceptions import (
    FunctionAccessViolation,
    MultiStatementViolation,
    ReadOnlyViolation,
    SyntaxViolation,
    TableAccessViolation,
)

ALLOWED_ROOT_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Select,
    exp.SetOperation,
)

FORBIDDEN_NESTED_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Into,
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Merge,
    exp.Command,
    exp.Copy,
    exp.TruncateTable,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
    exp.Grant,
    exp.Revoke,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
)

RESTRICTED_FILE_FUNCTIONS: frozenset[str] = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "read_text",
        "read_blob",
        "glob",
        "sniff_csv",
        "parquet_scan",
        "iceberg_scan",
    }
)

_FROM_CLAUSE_EXIT_TOKENS: frozenset[TokenType] = frozenset(
    {
        TokenType.WHERE,
        TokenType.GROUP_BY,
        TokenType.HAVING,
        TokenType.ORDER_BY,
        TokenType.LIMIT,
        TokenType.OFFSET,
        TokenType.FETCH,
        TokenType.UNION,
        TokenType.INTERSECT,
        TokenType.EXCEPT,
        TokenType.SET,
        TokenType.SELECT,
        TokenType.QUALIFY,
        TokenType.WINDOW,
        TokenType.VALUES,
        TokenType.SEMICOLON,
    }
)


class GuardrailResult(BaseModel):
    """Outcome of validating and rewriting a SQL query through ASTGuard."""

    original_sql: str
    rewritten_sql: str
    referenced_tables: list[str]
    applied_limit: int
    limit_was_injected: bool
    limit_was_clamped: bool
    warnings: list[str] = Field(default_factory=list)


def parse_single_statement(sql: str, dialect: str) -> exp.Expression:
    """Strictly parse SQL and enforce exactly one non-empty statement."""
    if not sql or not sql.strip():
        raise SyntaxViolation(
            "SQL query is empty.",
            suggestion="Provide a single valid SELECT statement.",
        )

    try:
        expressions = sqlglot.parse(sql, read=dialect, error_level=sqlglot.ErrorLevel.RAISE)
    except ParseError as exc:
        raise SyntaxViolation(
            f"Failed to parse SQL for dialect '{dialect}': {exc}",
            suggestion=f"Check the SQL syntax and ensure it is valid {dialect} SQL.",
        ) from exc

    statements = [
        expr for expr in expressions if expr is not None and not isinstance(expr, exp.Semicolon)
    ]

    if not statements:
        raise SyntaxViolation(
            "SQL query contains no executable statements (empty or comment-only).",
            suggestion="Provide a single valid SELECT statement.",
        )

    if len(statements) > 1:
        raise MultiStatementViolation(
            f"Multiple SQL statements detected ({len(statements)}). Only a single statement is allowed.",
            suggestion="Submit one SELECT statement per request without stacked queries.",
        )

    return statements[0]


def enforce_read_only(ast: exp.Expression) -> None:
    """Ensure the root statement is read-only and contains no nested write/DDL nodes."""
    if not isinstance(ast, ALLOWED_ROOT_TYPES):
        stmt_type = type(ast).__name__
        raise ReadOnlyViolation(
            f"Statement type '{stmt_type}' is not allowed. Only read-only SELECT and set operations are permitted.",
            suggestion="Rewrite the query as a read-only SELECT, UNION, INTERSECT, or EXCEPT statement.",
        )

    for node in ast.walk():
        if isinstance(node, FORBIDDEN_NESTED_TYPES):
            node_type = type(node).__name__
            raise ReadOnlyViolation(
                f"Nested write or DDL operation '{node_type}' is not allowed inside a read-only query.",
                suggestion="Remove any SELECT INTO, DDL, DML, or data-modifying CTE clauses.",
            )


def _find_string_table_literals(sql: str, dialect: str) -> list[str]:
    """Detect single-quoted string literals used directly as table sources in FROM/JOIN."""
    tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    found: list[str] = []

    # Stack tracks whether the current paren level is inside a FROM table list.
    # For function calls like FROM func('a', 'b'), the inner paren starts as False
    # so comma-separated string arguments are not mistaken for table sources.
    in_from_stack: list[bool] = [False]
    prev_type: TokenType | None = None

    for tok in tokens:
        ttype = tok.token_type

        if ttype == TokenType.L_PAREN:
            in_from_stack.append(False)
            prev_type = ttype
            continue
        if ttype == TokenType.R_PAREN:
            if len(in_from_stack) > 1:
                in_from_stack.pop()
            prev_type = ttype
            continue

        if ttype in (TokenType.FROM, TokenType.JOIN):
            in_from_stack[-1] = True
            prev_type = ttype
            continue

        if ttype in _FROM_CLAUSE_EXIT_TOKENS:
            in_from_stack[-1] = False
            prev_type = ttype
            continue

        if ttype == TokenType.STRING and (
            prev_type in (TokenType.FROM, TokenType.JOIN)
            or (prev_type == TokenType.COMMA and in_from_stack[-1])
        ):
            found.append(tok.text)

        prev_type = ttype

    return found


def enforce_function_restrictions(
    ast: exp.Expression,
    sql: str,
    dialect: str,
    *,
    allow_file_functions: bool,
) -> None:
    """Block file-reading and system table/scalar functions when disabled."""
    if allow_file_functions:
        return

    for node in ast.walk():
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Literal) and node.this.is_string:
            raise FunctionAccessViolation(
                f"Direct file path access via string literal '{node.this.this}' is not allowed.",
                suggestion="Query an allowlisted database table instead, or enable allow_file_functions in engine config.",
            )

        if isinstance(node, exp.Anonymous):
            func_name = node.name.lower()
            if func_name in RESTRICTED_FILE_FUNCTIONS:
                raise FunctionAccessViolation(
                    f"Restricted file/system function '{func_name}' is not allowed.",
                    suggestion="Query an allowlisted database table instead, or enable allow_file_functions in engine config.",
                )
        elif isinstance(node, exp.Func):
            func_name = node.sql_name().lower()
            if func_name in RESTRICTED_FILE_FUNCTIONS:
                raise FunctionAccessViolation(
                    f"Restricted file/system function '{func_name}' is not allowed.",
                    suggestion="Query an allowlisted database table instead, or enable allow_file_functions in engine config.",
                )

    # sqlglot 30.x parses DuckDB `FROM 'file.parquet'` as Table(this=Identifier(quoted=True)),
    # so inspect tokenized FROM/JOIN positions to catch single-quoted file path literals.
    string_tables = _find_string_table_literals(sql, dialect)
    if string_tables:
        raise FunctionAccessViolation(
            f"Direct file path access via string literal '{string_tables[0]}' is not allowed.",
            suggestion="Query an allowlisted database table instead, or enable allow_file_functions in engine config.",
        )


def _extract_physical_tables(ast: exp.Expression) -> list[exp.Table]:
    """Extract physical table references while ignoring CTE aliases and derived subqueries."""
    tables: list[exp.Table] = []
    scope = build_scope(ast)

    if scope is not None:
        for current_scope in scope.traverse():
            for _node, source in current_scope.selected_sources.values():
                if isinstance(source, exp.Table) and not isinstance(source.this, exp.Func) and source.name:
                    tables.append(source)
        return tables

    cte_names = {
        cte.alias_or_name.lower()
        for cte in ast.find_all(exp.CTE)
        if cte.alias_or_name
    }
    for table in ast.find_all(exp.Table):
        if isinstance(table.this, exp.Func) or not table.name:
            continue
        if not table.db and table.name.lower() in cte_names:
            continue
        tables.append(table)
    return tables


def _is_schema_allowed(schema: str, allowed_schemas: Sequence[str]) -> bool:
    for pattern in allowed_schemas:
        norm = pattern.lower()
        if norm == "*" or fnmatchcase(schema, norm):
            return True
    return False


def _is_table_allowed(
    qualified: str,
    bare_name: str,
    has_explicit_schema: bool,
    allowed_tables: Sequence[str],
) -> bool:
    for pattern in allowed_tables:
        norm = pattern.lower()
        if norm == "*" or fnmatchcase(qualified, norm):
            return True
        if not has_explicit_schema and fnmatchcase(bare_name, norm):
            return True
    return False


def is_table_reference_allowed(
    schema: str | None,
    table: str,
    *,
    allowed_schemas: Sequence[str],
    allowed_tables: Sequence[str],
    default_schema: str = "main",
) -> bool:
    """Check whether a (schema, table) pair is permitted by engine allowlists."""
    table_name = table.strip().lower()
    raw_schema = schema.strip().lower() if schema else ""
    has_explicit_schema = bool(raw_schema)
    resolved_schema = raw_schema or default_schema.lower()
    qualified = f"{resolved_schema}.{table_name}"
    return _is_schema_allowed(resolved_schema, allowed_schemas) and _is_table_allowed(
        qualified, table_name, has_explicit_schema, allowed_tables
    )


def enforce_table_allowlist(
    ast: exp.Expression,
    *,
    allowed_schemas: Sequence[str],
    allowed_tables: Sequence[str],
    default_schema: str = "main",
) -> list[str]:
    """Validate all physical tables against schema and table allowlists."""
    norm_default_schema = default_schema.lower()
    physical_tables = _extract_physical_tables(ast)

    referenced: list[str] = []
    seen: set[str] = set()
    denied: list[str] = []
    denied_seen: set[str] = set()

    for table in physical_tables:
        table_name = table.name.lower()
        raw_schema = table.db.lower() if table.db else ""
        has_explicit_schema = bool(raw_schema)
        schema = raw_schema or norm_default_schema
        qualified = f"{schema}.{table_name}"

        if qualified not in seen:
            seen.add(qualified)
            referenced.append(qualified)

        schema_ok = _is_schema_allowed(schema, allowed_schemas)
        table_ok = _is_table_allowed(qualified, table_name, has_explicit_schema, allowed_tables)

        if not (schema_ok and table_ok) and qualified not in denied_seen:
            denied_seen.add(qualified)
            denied.append(qualified)

    if denied:
        schemas_desc = ", ".join(allowed_schemas) if allowed_schemas else "(none)"
        tables_desc = ", ".join(allowed_tables) if allowed_tables else "(none)"
        raise TableAccessViolation(
            f"Access denied to table(s): {', '.join(denied)}.",
            suggestion=(
                f"Use only allowed schemas [{schemas_desc}] "
                f"and allowed table patterns [{tables_desc}]."
            ),
        )

    return referenced


def apply_limit_policy(
    ast: exp.Expression,
    *,
    default_limit: int,
    hard_max_limit: int,
) -> tuple[exp.Expression, int, bool, bool, list[str]]:
    """Inject default LIMIT when absent or clamp existing LIMIT to hard_max_limit."""
    warnings: list[str] = []
    limit_node = ast.args.get("limit")

    if limit_node is None:
        return ast.limit(default_limit, copy=False), default_limit, True, False, warnings

    if isinstance(limit_node, exp.Fetch):
        inner = limit_node.args.get("count")
    else:
        inner = limit_node.expression

    if isinstance(inner, exp.Literal) and inner.is_int:
        limit_val = int(inner.this)
        if limit_val < 0:
            warnings.append(
                f"Negative LIMIT ({limit_val}) replaced with hard_max_limit ({hard_max_limit})."
            )
            return ast.limit(hard_max_limit, copy=False), hard_max_limit, False, True, warnings
        if limit_val > hard_max_limit:
            warnings.append(
                f"Requested LIMIT ({limit_val}) exceeded hard_max_limit ({hard_max_limit}) "
                f"and was clamped to {hard_max_limit}."
            )
            return ast.limit(hard_max_limit, copy=False), hard_max_limit, False, True, warnings
        return ast, limit_val, False, False, warnings

    warnings.append(
        f"Non-literal LIMIT expression replaced with hard_max_limit ({hard_max_limit})."
    )
    return ast.limit(hard_max_limit, copy=False), hard_max_limit, False, True, warnings
