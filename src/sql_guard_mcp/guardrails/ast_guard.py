"""Dialect-aware sqlglot AST guardrail validator and rewriter."""

from __future__ import annotations

from collections.abc import Sequence

import sqlglot

from sql_guard_mcp.config import DefaultsConfig, EngineConfig
from sql_guard_mcp.guardrails.rules import (
    GuardrailResult,
    apply_limit_policy,
    enforce_function_restrictions,
    enforce_read_only,
    enforce_table_allowlist,
    parse_single_statement,
)


class ASTGuard:
    """Validates and rewrites SQL queries through an ordered guardrail pipeline."""

    def __init__(
        self,
        *,
        dialect: str,
        allowed_schemas: Sequence[str],
        allowed_tables: Sequence[str],
        default_limit: int = 100,
        hard_max_limit: int = 1000,
        allow_file_functions: bool = False,
        default_schema: str = "main",
    ) -> None:
        normalized_dialect = dialect.strip().lower()
        sqlglot.Dialect.get_or_raise(normalized_dialect)

        if default_limit <= 0:
            raise ValueError(f"default_limit must be positive, got {default_limit}.")
        if hard_max_limit <= 0:
            raise ValueError(f"hard_max_limit must be positive, got {hard_max_limit}.")
        if default_limit > hard_max_limit:
            raise ValueError(
                f"default_limit ({default_limit}) cannot exceed hard_max_limit ({hard_max_limit})."
            )

        self.dialect = normalized_dialect
        self.allowed_schemas = tuple(allowed_schemas)
        self.allowed_tables = tuple(allowed_tables)
        self.default_limit = default_limit
        self.hard_max_limit = hard_max_limit
        self.allow_file_functions = allow_file_functions
        self.default_schema = default_schema

    @classmethod
    def from_engine_config(
        cls,
        engine: EngineConfig,
        defaults: DefaultsConfig | None = None,
    ) -> ASTGuard:
        """Construct an ASTGuard from an EngineConfig with inherited defaults."""
        policy = engine.resolve_policy(defaults or DefaultsConfig())
        return cls(
            dialect=engine.dialect,
            allowed_schemas=engine.allowed_schemas,
            allowed_tables=engine.allowed_tables,
            default_limit=policy.default_limit,
            hard_max_limit=policy.hard_max_limit,
            allow_file_functions=engine.allow_file_functions,
            default_schema=engine.default_schema,
        )

    def validate_and_rewrite(self, sql: str) -> GuardrailResult:
        """Execute the full guardrail pipeline and emit dialect-native SQL."""
        # 1. Strict parse & single-statement enforcement
        ast = parse_single_statement(sql, self.dialect)

        # 2. Read-only statement allowlist & nested write/DDL scan
        enforce_read_only(ast)

        # 3. Restricted file/system functions & direct path literals
        enforce_function_restrictions(
            ast,
            sql,
            self.dialect,
            allow_file_functions=self.allow_file_functions,
        )

        # 4. CTE-aware table & schema allowlist
        referenced_tables = enforce_table_allowlist(
            ast,
            allowed_schemas=self.allowed_schemas,
            allowed_tables=self.allowed_tables,
            default_schema=self.default_schema,
        )

        # 5. Auto-inject & clamp LIMIT
        ast, applied_limit, limit_was_injected, limit_was_clamped, warnings = apply_limit_policy(
            ast,
            default_limit=self.default_limit,
            hard_max_limit=self.hard_max_limit,
        )

        rewritten_sql = ast.sql(dialect=self.dialect)

        return GuardrailResult(
            original_sql=sql,
            rewritten_sql=rewritten_sql,
            referenced_tables=referenced_tables,
            applied_limit=applied_limit,
            limit_was_injected=limit_was_injected,
            limit_was_clamped=limit_was_clamped,
            warnings=warnings,
        )
