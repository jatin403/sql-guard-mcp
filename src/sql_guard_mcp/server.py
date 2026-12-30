"""FastMCP server runtime, tool registrations, lifespan, and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP

from sql_guard_mcp.config import AppConfig, EngineConfig, ResolvedPolicy, load_config
from sql_guard_mcp.engines.base import EngineAdapter
from sql_guard_mcp.engines.registry import AdapterRegistry
from sql_guard_mcp.guardrails.ast_guard import ASTGuard
from sql_guard_mcp.guardrails.exceptions import (
    ExplainGateViolation,
    GuardrailViolation,
    TableAccessViolation,
)
from sql_guard_mcp.guardrails.explain_gate import evaluate_explain_gate
from sql_guard_mcp.guardrails.rules import is_table_reference_allowed
from sql_guard_mcp.telemetry import AuditEvent, AuditLogger, hash_sql

logger = logging.getLogger(__name__)


def _unknown_engine_error(engine: str, available: list[str]) -> dict[str, Any]:
    return {
        "error": "unknown_engine",
        "message": f"Unknown engine '{engine}'.",
        "available_engines": available,
        "suggestion": f"Choose one of the configured engines: {', '.join(available) or '(none)'}.",
    }


def _execution_error(message: str) -> dict[str, str]:
    return {
        "error": "execution_error",
        "message": message,
    }


class SQLGuardRuntime:
    """Core guardrailed execution runtime decoupled from MCP transport wiring."""

    def __init__(
        self,
        app_config: AppConfig,
        *,
        registry: AdapterRegistry | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        self.app_config = app_config
        self.registry = registry or AdapterRegistry()
        self.audit_logger = audit_logger or AuditLogger()
        self.adapters: dict[str, EngineAdapter] = self.registry.create_all(app_config)
        self._policies: dict[str, ResolvedPolicy] = {}
        self._guards: dict[str, ASTGuard] = {}

        for name, engine_cfg in app_config.engines.items():
            self._policies[name] = engine_cfg.resolve_policy(app_config.defaults)
            self._guards[name] = ASTGuard.from_engine_config(engine_cfg, app_config.defaults)

    async def start(self) -> None:
        """Connect all configured engine adapters."""
        for name, adapter in self.adapters.items():
            logger.info("Connecting engine '%s' (%s)", name, adapter.sqlglot_dialect)
            await adapter.connect()

    async def stop(self) -> None:
        """Close all configured engine adapters."""
        for name, adapter in self.adapters.items():
            try:
                logger.info("Closing engine '%s'", name)
                await adapter.close()
            except Exception:
                logger.exception("Error while closing engine '%s'", name)

    def _resolve_engine(
        self, engine: str
    ) -> tuple[EngineConfig, ResolvedPolicy, ASTGuard, EngineAdapter] | None:
        if engine not in self.adapters:
            return None
        return (
            self.app_config.engines[engine],
            self._policies[engine],
            self._guards[engine],
            self.adapters[engine],
        )

    @staticmethod
    def _is_table_allowed(
        engine_cfg: EngineConfig,
        schema: str | None,
        table: str,
    ) -> bool:
        return is_table_reference_allowed(
            schema,
            table,
            allowed_schemas=engine_cfg.allowed_schemas,
            allowed_tables=engine_cfg.allowed_tables,
            default_schema=engine_cfg.default_schema,
        )

    @staticmethod
    def _split_table_ref(
        engine_cfg: EngineConfig,
        table: str,
        schema: str | None,
    ) -> tuple[str, str]:
        resolved_schema = schema
        resolved_table = table.strip()
        if "." in resolved_table:
            parts = resolved_table.split(".", 1)
            resolved_schema = parts[0].strip()
            resolved_table = parts[1].strip()
        if not resolved_schema:
            resolved_schema = engine_cfg.default_schema
        return resolved_schema, resolved_table

    def list_engines(self) -> dict[str, Any]:
        """Return configured engines and their effective guardrail policies."""
        engines: list[dict[str, Any]] = []
        for name, cfg in self.app_config.engines.items():
            policy = self._policies[name]
            engines.append(
                {
                    "name": name,
                    "type": cfg.type,
                    "dialect": cfg.dialect,
                    "allowed_schemas": list(cfg.allowed_schemas),
                    "default_limit": policy.default_limit,
                    "hard_max_limit": policy.hard_max_limit,
                    "explain_gate": {"mode": policy.explain_gate.mode},
                }
            )
        return {"engines": engines}

    async def list_tables(self, engine: str, schema: str | None = None) -> dict[str, Any]:
        """List allowlist-filtered tables available on the specified engine."""
        resolved = self._resolve_engine(engine)
        if resolved is None:
            return _unknown_engine_error(engine, sorted(self.adapters))
        engine_cfg, _policy, _guard, adapter = resolved

        try:
            raw_tables = await adapter.list_tables(schema=schema)
        except Exception as exc:
            logger.exception("list_tables failed on engine '%s'", engine)
            return _execution_error(f"Failed to list tables on engine '{engine}': {exc}")

        filtered = [
            entry
            for entry in raw_tables
            if self._is_table_allowed(engine_cfg, entry.get("schema"), entry.get("table", ""))
        ]
        return {"engine": engine, "tables": filtered}

    async def describe_table(
        self,
        engine: str,
        table: str,
        schema: str | None = None,
    ) -> dict[str, Any]:
        """Validate allowlist access and return ordered column metadata."""
        resolved = self._resolve_engine(engine)
        if resolved is None:
            return _unknown_engine_error(engine, sorted(self.adapters))
        engine_cfg, _policy, _guard, adapter = resolved

        resolved_schema, resolved_table = self._split_table_ref(engine_cfg, table, schema)
        if not self._is_table_allowed(engine_cfg, resolved_schema, resolved_table):
            schemas_desc = ", ".join(engine_cfg.allowed_schemas) or "(none)"
            tables_desc = ", ".join(engine_cfg.allowed_tables) or "(none)"
            exc = TableAccessViolation(
                f"Access denied to table '{resolved_schema}.{resolved_table}'.",
                suggestion=(
                    f"Use only allowed schemas [{schemas_desc}] "
                    f"and allowed table patterns [{tables_desc}]."
                ),
            )
            self.audit_logger.log(
                AuditEvent(
                    event="metadata_blocked",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    verdict="blocked",
                    rule=exc.rule,
                )
            )
            return exc.to_dict()

        try:
            columns = await adapter.describe_table(resolved_table, schema=resolved_schema)
        except Exception as exc:
            logger.exception("describe_table failed on engine '%s'", engine)
            return _execution_error(f"Failed to describe table on engine '{engine}': {exc}")

        return {
            "engine": engine,
            "schema": resolved_schema,
            "table": resolved_table,
            "columns": columns,
        }

    async def explain_query(self, engine: str, sql: str) -> dict[str, Any]:
        """Validate SQL, run EXPLAIN, and report gate verdict without executing."""
        resolved = self._resolve_engine(engine)
        if resolved is None:
            return _unknown_engine_error(engine, sorted(self.adapters))
        engine_cfg, policy, guard, adapter = resolved

        qhash = hash_sql(sql)
        try:
            guard_result = guard.validate_and_rewrite(sql)
        except GuardrailViolation as exc:
            self.audit_logger.log(
                AuditEvent(
                    event="query_blocked",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    query_hash=qhash,
                    original_sql=sql,
                    verdict="blocked",
                    rule=exc.rule,
                )
            )
            return exc.to_dict()

        try:
            plan = await adapter.explain(guard_result.rewritten_sql)
        except Exception as exc:
            logger.exception("EXPLAIN failed on engine '%s'", engine)
            self.audit_logger.log(
                AuditEvent(
                    event="query_error",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    query_hash=qhash,
                    original_sql=sql,
                    rewritten_sql=guard_result.rewritten_sql,
                    verdict="error",
                )
            )
            return _execution_error(f"EXPLAIN failed on engine '{engine}': {exc}")

        gate_verdict = "pass"
        warnings = list(guard_result.warnings)
        blocking_reason: str | None = None
        suggestion: str | None = None

        try:
            gate_warnings = evaluate_explain_gate(plan, policy.explain_gate)
            if gate_warnings:
                gate_verdict = "warn"
                warnings.extend(gate_warnings)
        except ExplainGateViolation as exc:
            gate_verdict = "block"
            blocking_reason = exc.message
            suggestion = exc.suggestion

        self.audit_logger.log(
            AuditEvent(
                event="explain_executed",
                engine=engine,
                dialect=engine_cfg.dialect,
                query_hash=qhash,
                original_sql=sql,
                rewritten_sql=guard_result.rewritten_sql,
                verdict="blocked" if gate_verdict == "block" else "allowed",
                rule="explain_gate" if gate_verdict == "block" else None,
                warnings=warnings,
            )
        )

        return {
            "engine": engine,
            "rewritten_sql": guard_result.rewritten_sql,
            "plan": plan.model_dump(),
            "gate_mode": policy.explain_gate.mode,
            "gate_verdict": gate_verdict,
            "warnings": warnings,
            "blocking_reason": blocking_reason,
            "suggestion": suggestion,
        }

    async def query(self, engine: str, sql: str) -> dict[str, Any]:
        """Run the full AST guardrail, EXPLAIN gate, and execution pipeline."""
        resolved = self._resolve_engine(engine)
        if resolved is None:
            return _unknown_engine_error(engine, sorted(self.adapters))
        engine_cfg, policy, guard, adapter = resolved

        qhash = hash_sql(sql)
        rewritten_sql: str | None = None

        try:
            guard_result = guard.validate_and_rewrite(sql)
            rewritten_sql = guard_result.rewritten_sql

            gate_warnings: list[str] = []
            if policy.explain_gate.mode != "off":
                plan = await adapter.explain(rewritten_sql)
                gate_warnings = evaluate_explain_gate(plan, policy.explain_gate)

            result = await adapter.execute(
                rewritten_sql,
                timeout_seconds=policy.query_timeout_seconds,
                expected_limit=guard_result.applied_limit,
            )
        except GuardrailViolation as exc:
            self.audit_logger.log(
                AuditEvent(
                    event="query_blocked",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    query_hash=qhash,
                    original_sql=sql,
                    rewritten_sql=rewritten_sql,
                    verdict="blocked",
                    rule=exc.rule,
                )
            )
            return exc.to_dict()
        except TimeoutError as exc:
            self.audit_logger.log(
                AuditEvent(
                    event="query_error",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    query_hash=qhash,
                    original_sql=sql,
                    rewritten_sql=rewritten_sql,
                    verdict="error",
                )
            )
            return _execution_error(str(exc))
        except Exception as exc:
            logger.exception("Query execution failed on engine '%s'", engine)
            self.audit_logger.log(
                AuditEvent(
                    event="query_error",
                    engine=engine,
                    dialect=engine_cfg.dialect,
                    query_hash=qhash,
                    original_sql=sql,
                    rewritten_sql=rewritten_sql,
                    verdict="error",
                )
            )
            return _execution_error(f"Query execution failed on engine '{engine}': {exc}")

        warnings = [*guard_result.warnings, *gate_warnings]
        self.audit_logger.log(
            AuditEvent(
                event="query_executed",
                engine=engine,
                dialect=engine_cfg.dialect,
                query_hash=qhash,
                original_sql=sql,
                rewritten_sql=result.executed_sql,
                verdict="allowed",
                warnings=warnings,
                row_count=result.row_count,
                execution_ms=result.execution_ms,
            )
        )

        return {
            "engine": engine,
            "columns": result.columns,
            "rows": result.rows,
            "row_count": result.row_count,
            "truncated": result.truncated,
            "execution_ms": result.execution_ms,
            "executed_sql": result.executed_sql,
            "warnings": warnings,
        }


def create_server(
    app_config: AppConfig,
    *,
    registry: AdapterRegistry | None = None,
    audit_logger: AuditLogger | None = None,
) -> FastMCP:
    """Create and wire a FastMCP server exposing the 5 guardrailed SQL tools."""
    runtime = SQLGuardRuntime(app_config, registry=registry, audit_logger=audit_logger)

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        await runtime.start()
        try:
            yield {"runtime": runtime}
        finally:
            await runtime.stop()

    mcp = FastMCP(name=app_config.server.name, lifespan=lifespan)

    @mcp.tool()
    async def list_engines() -> dict[str, Any]:
        """List configured analytical engines and their effective guardrail policies."""
        return runtime.list_engines()

    @mcp.tool()
    async def list_tables(engine: str, schema: str | None = None) -> dict[str, Any]:
        """List allowlist-filtered tables available on the given engine."""
        return await runtime.list_tables(engine=engine, schema=schema)

    @mcp.tool()
    async def describe_table(
        engine: str,
        table: str,
        schema: str | None = None,
    ) -> dict[str, Any]:
        """Describe columns for an allowlisted table on the given engine."""
        return await runtime.describe_table(engine=engine, table=table, schema=schema)

    @mcp.tool()
    async def explain_query(engine: str, sql: str) -> dict[str, Any]:
        """Validate SQL, run EXPLAIN, and inspect the gate verdict without executing."""
        return await runtime.explain_query(engine=engine, sql=sql)

    @mcp.tool()
    async def query(engine: str, sql: str) -> dict[str, Any]:
        """Validate, rewrite, EXPLAIN-gate, and execute a read-only SQL query."""
        return await runtime.query(engine=engine, sql=sql)

    return mcp


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for running the sql-guard-mcp server."""
    parser = argparse.ArgumentParser(description="Guardrailed Multi-Engine Analytical MCP Server")
    parser.add_argument(
        "--config",
        default=os.environ.get("SQL_GUARD_CONFIG", "config.yaml"),
        help="Path to YAML configuration file (env: SQL_GUARD_CONFIG).",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        help="MCP transport mode (default: stdio).",
    )
    args = parser.parse_args(argv)

    app_config = load_config(args.config)
    logging.basicConfig(
        level=app_config.server.log_level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )

    server = create_server(app_config)
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
