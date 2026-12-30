"""Tests for config loading, structured guardrail exceptions, and ASTGuard."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from sql_guard_mcp.config import (
    DefaultsConfig,
    EngineConfig,
    ExplainGateConfig,
    load_config,
)
from sql_guard_mcp.guardrails import (
    ASTGuard,
    ExplainGateViolation,
    FunctionAccessViolation,
    GuardrailResult,
    GuardrailViolation,
    MultiStatementViolation,
    ReadOnlyViolation,
    SyntaxViolation,
    TableAccessViolation,
)


def _make_guard(
    *,
    dialect: str = "duckdb",
    allowed_schemas: list[str] | None = None,
    allowed_tables: list[str] | None = None,
    default_limit: int = 100,
    hard_max_limit: int = 1000,
    allow_file_functions: bool = False,
    default_schema: str = "main",
) -> ASTGuard:
    return ASTGuard(
        dialect=dialect,
        allowed_schemas=["main", "analytics"] if allowed_schemas is None else allowed_schemas,
        allowed_tables=(
            ["main.orders", "main.customers", "analytics.orders", "analytics.items"]
            if allowed_tables is None
            else allowed_tables
        ),
        default_limit=default_limit,
        hard_max_limit=hard_max_limit,
        allow_file_functions=allow_file_functions,
        default_schema=default_schema,
    )


# ---------------------------------------------------------------------------
# Valid queries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected_tables"),
    [
        ("SELECT * FROM analytics.orders", ["analytics.orders"]),
        (
            "SELECT o.id, i.sku FROM analytics.orders o JOIN analytics.items i ON o.id = i.order_id",
            ["analytics.orders", "analytics.items"],
        ),
        (
            "SELECT * FROM (SELECT id FROM analytics.orders WHERE amount > 10) sub",
            ["analytics.orders"],
        ),
        (
            "WITH recent AS (SELECT id, amount FROM analytics.orders WHERE amount > 50) SELECT * FROM recent",
            ["analytics.orders"],
        ),
        (
            "SELECT id FROM analytics.orders UNION ALL SELECT id FROM analytics.items",
            ["analytics.orders", "analytics.items"],
        ),
        (
            "SELECT id FROM analytics.orders INTERSECT SELECT order_id FROM analytics.items",
            ["analytics.orders", "analytics.items"],
        ),
        (
            "SELECT id FROM analytics.orders EXCEPT SELECT order_id FROM analytics.items",
            ["analytics.orders", "analytics.items"],
        ),
        # Unqualified table resolves against default_schema="main"
        ("SELECT * FROM orders", ["main.orders"]),
        # Scalar literal query with no physical tables
        ("SELECT 1 AS ok", []),
        # Clean single trailing semicolon with comment
        ("SELECT 1; -- ok", []),
        ("SELECT * FROM analytics.orders; -- trailing comment", ["analytics.orders"]),
    ],
)
def test_valid_queries_pass_and_inject_default_limit(
    sql: str, expected_tables: list[str]
) -> None:
    guard = _make_guard()
    result = guard.validate_and_rewrite(sql)

    assert isinstance(result, GuardrailResult)
    assert result.original_sql == sql
    assert result.applied_limit == 100
    assert result.limit_was_injected is True
    assert result.limit_was_clamped is False
    assert result.warnings == []
    assert "LIMIT 100" in result.rewritten_sql.upper()
    assert result.referenced_tables == expected_tables


# ---------------------------------------------------------------------------
# LIMIT handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected_limit", "expected_injected", "expected_clamped", "expect_warning"),
    [
        ("SELECT * FROM analytics.orders LIMIT 25", 25, False, False, False),
        ("SELECT * FROM analytics.orders LIMIT 1000", 1000, False, False, False),
        ("SELECT * FROM analytics.orders LIMIT 0", 0, False, False, False),
        ("SELECT * FROM analytics.orders LIMIT 5000", 1000, False, True, True),
        ("SELECT * FROM analytics.orders LIMIT ALL", 1000, False, True, True),
        ("SELECT * FROM analytics.orders LIMIT (SELECT 10)", 1000, False, True, True),
        ("SELECT * FROM analytics.orders LIMIT -5", 1000, False, True, True),
    ],
)
def test_limit_handling(
    sql: str,
    expected_limit: int,
    expected_injected: bool,
    expected_clamped: bool,
    expect_warning: bool,
) -> None:
    guard = _make_guard(default_limit=100, hard_max_limit=1000)
    result = guard.validate_and_rewrite(sql)

    assert result.applied_limit == expected_limit
    assert result.limit_was_injected is expected_injected
    assert result.limit_was_clamped is expected_clamped
    assert bool(result.warnings) is expect_warning
    assert f"LIMIT {expected_limit}" in result.rewritten_sql.upper()


# ---------------------------------------------------------------------------
# Multi-dialect emit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "expected_fragment"),
    [
        ("duckdb", "LIMIT 100"),
        ("tsql", "TOP 100"),
        ("oracle", "FETCH FIRST 100 ROWS ONLY"),
    ],
)
def test_multi_dialect_emit(dialect: str, expected_fragment: str) -> None:
    guard = _make_guard(dialect=dialect)
    result = guard.validate_and_rewrite("SELECT * FROM analytics.orders")

    assert result.applied_limit == 100
    assert result.limit_was_injected is True
    assert expected_fragment in result.rewritten_sql.upper()


def test_oracle_fetch_first_clamping() -> None:
    guard = _make_guard(dialect="oracle", default_limit=100, hard_max_limit=1000)
    result = guard.validate_and_rewrite(
        "SELECT * FROM analytics.orders FETCH FIRST 5000 ROWS ONLY"
    )
    assert result.applied_limit == 1000
    assert result.limit_was_clamped is True
    assert "FETCH FIRST 1000 ROWS ONLY" in result.rewritten_sql.upper()


def test_tsql_top_clamping() -> None:
    guard = _make_guard(dialect="tsql", default_limit=100, hard_max_limit=1000)
    result = guard.validate_and_rewrite("SELECT TOP 5000 * FROM analytics.orders")
    assert result.applied_limit == 1000
    assert result.limit_was_clamped is True
    assert "TOP 1000" in result.rewritten_sql.upper()


# ---------------------------------------------------------------------------
# Stacked queries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE analytics.orders;",
        "SELECT * FROM analytics.orders; SELECT * FROM analytics.items",
        "SELECT 1; SELECT 2;",
    ],
)
def test_stacked_queries_blocked(sql: str) -> None:
    guard = _make_guard()
    with pytest.raises(MultiStatementViolation) as exc_info:
        guard.validate_and_rewrite(sql)
    assert exc_info.value.rule == "single_statement_only"


def test_trailing_semicolon_with_comment_allowed() -> None:
    guard = _make_guard()
    result = guard.validate_and_rewrite("SELECT 1; -- ok")
    assert result.applied_limit == 100
    assert "LIMIT 100" in result.rewritten_sql.upper()


# ---------------------------------------------------------------------------
# DDL / DML & Stealth writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE analytics.orders",
        "DELETE FROM analytics.orders WHERE id = 1",
        "UPDATE analytics.orders SET amount = 0",
        "INSERT INTO analytics.orders VALUES (1, 100)",
        "ALTER TABLE analytics.orders ADD COLUMN note TEXT",
        "TRUNCATE TABLE analytics.orders",
        "PRAGMA show_tables",
        "ATTACH 'other.db' AS other",
        "COPY analytics.orders TO '/tmp/out.csv'",
        "CREATE TABLE analytics.evil (id INT)",
        "MERGE INTO analytics.orders USING analytics.items ON orders.id = items.order_id WHEN MATCHED THEN DELETE",
        # Stealth writes
        "SELECT * INTO evil FROM analytics.orders",
        "WITH x AS (DELETE FROM analytics.orders RETURNING *) SELECT * FROM x",
        "WITH x AS (UPDATE analytics.orders SET amount = 0 RETURNING *) SELECT * FROM x",
        "WITH x AS (INSERT INTO analytics.orders VALUES (1) RETURNING *) SELECT * FROM x",
    ],
)
def test_ddl_dml_and_stealth_writes_blocked(sql: str) -> None:
    guard = _make_guard()
    with pytest.raises(ReadOnlyViolation) as exc_info:
        guard.validate_and_rewrite(sql)
    assert exc_info.value.rule == "read_only_only"


# ---------------------------------------------------------------------------
# Allowlist bypass attempts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM secret.users",
        "SELECT * FROM analytics.payroll",
        # CTE shadowing a blocked table name while reading a blocked physical table
        "WITH payroll AS (SELECT * FROM secret.users) SELECT * FROM payroll",
        # Blocked table hidden inside a subquery / EXISTS / scalar subquery
        "SELECT * FROM analytics.orders WHERE EXISTS (SELECT 1 FROM secret.users)",
        "SELECT (SELECT count(*) FROM secret.users) AS c FROM analytics.orders",
        # Blocked table in second branch of UNION ALL
        "SELECT id FROM analytics.orders UNION ALL SELECT id FROM analytics.payroll",
    ],
)
def test_table_allowlist_violations(sql: str) -> None:
    guard = _make_guard()
    with pytest.raises(TableAccessViolation) as exc_info:
        guard.validate_and_rewrite(sql)
    assert exc_info.value.rule == "table_allowlist"
    assert exc_info.value.suggestion is not None


def test_empty_allowlist_denies_all_tables() -> None:
    guard = _make_guard(allowed_schemas=[], allowed_tables=[])
    with pytest.raises(TableAccessViolation):
        guard.validate_and_rewrite("SELECT * FROM analytics.orders")


def test_wildcard_schema_and_glob_table_allowlist() -> None:
    guard = _make_guard(allowed_schemas=["*"], allowed_tables=["analytics.*"])
    result = guard.validate_and_rewrite("SELECT * FROM analytics.anything")
    assert result.referenced_tables == ["analytics.anything"]

    with pytest.raises(TableAccessViolation):
        guard.validate_and_rewrite("SELECT * FROM secret.anything")


def test_bare_table_allowlist_matches_unqualified_table() -> None:
    guard = _make_guard(allowed_schemas=["main"], allowed_tables=["orders"], default_schema="main")
    result = guard.validate_and_rewrite("SELECT * FROM orders")
    assert result.referenced_tables == ["main.orders"]


def test_cte_alias_is_not_mistaken_for_physical_table() -> None:
    guard = _make_guard(allowed_schemas=["analytics"], allowed_tables=["analytics.orders"])
    result = guard.validate_and_rewrite(
        "WITH payroll AS (SELECT id FROM analytics.orders) SELECT * FROM payroll"
    )
    assert result.referenced_tables == ["analytics.orders"]


# ---------------------------------------------------------------------------
# Restricted file / system functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_csv_auto('/etc/passwd')",
        "SELECT * FROM read_parquet('secret.parquet')",
        "SELECT * FROM read_json('data.json')",
        "SELECT * FROM read_json_auto('data.json')",
        "SELECT * FROM read_text('/etc/passwd')",
        "SELECT * FROM read_blob('/etc/passwd')",
        "SELECT * FROM glob('/etc/*')",
        "SELECT * FROM sniff_csv('/etc/passwd')",
        "SELECT * FROM parquet_scan('secret.parquet')",
        "SELECT * FROM iceberg_scan('s3://bucket/table')",
        "SELECT * FROM 'data.parquet'",
        "SELECT * FROM 'secret.parquet' AS s",
        "SELECT * FROM analytics.orders JOIN 'secret.parquet' ON 1 = 1",
        "SELECT * FROM analytics.orders, 'secret.parquet'",
        "SELECT READ_CSV('/etc/passwd')",
        "SELECT glob('/etc/*')",
    ],
)
def test_file_functions_and_path_literals_blocked(sql: str) -> None:
    guard = _make_guard(allow_file_functions=False)
    with pytest.raises(FunctionAccessViolation) as exc_info:
        guard.validate_and_rewrite(sql)
    assert exc_info.value.rule == "restricted_function"


def test_normal_string_literals_not_falsely_blocked() -> None:
    guard = _make_guard(allow_file_functions=False)
    result = guard.validate_and_rewrite(
        "SELECT 'hello', 'world' FROM analytics.orders WHERE status IN ('open', 'closed')"
    )
    assert result.referenced_tables == ["analytics.orders"]


def test_file_functions_allowed_when_enabled() -> None:
    guard = _make_guard(allow_file_functions=True)
    result = guard.validate_and_rewrite("SELECT * FROM read_parquet('data.parquet')")
    assert result.applied_limit == 100
    assert result.referenced_tables == []


# ---------------------------------------------------------------------------
# Malformed / empty SQL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "   ",
        "   -- just a comment",
        "/* block comment only */",
        "SELECT FROM WHERE",
    ],
)
def test_malformed_and_empty_sql_blocked(sql: str) -> None:
    guard = _make_guard()
    with pytest.raises(SyntaxViolation) as exc_info:
        guard.validate_and_rewrite(sql)
    assert exc_info.value.rule == "invalid_sql"


# ---------------------------------------------------------------------------
# Exception serialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_cls", "expected_rule"),
    [
        (SyntaxViolation, "invalid_sql"),
        (MultiStatementViolation, "single_statement_only"),
        (ReadOnlyViolation, "read_only_only"),
        (TableAccessViolation, "table_allowlist"),
        (FunctionAccessViolation, "restricted_function"),
        (ExplainGateViolation, "explain_gate"),
    ],
)
def test_exception_to_dict_schema(
    exc_cls: type[GuardrailViolation], expected_rule: str
) -> None:
    exc = exc_cls("blocked message", suggestion="try this instead")
    assert exc.rule == expected_rule
    assert exc.to_dict() == {
        "error": "guardrail_violation",
        "rule": expected_rule,
        "message": "blocked message",
        "suggestion": "try this instead",
    }


# ---------------------------------------------------------------------------
# Config models & YAML loader
# ---------------------------------------------------------------------------


def test_load_config_example_ignores_commented_env_vars() -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    cfg = load_config(example_path)

    assert cfg.server.name == "sql-guard-mcp"
    assert cfg.defaults.default_limit == 100
    assert cfg.defaults.hard_max_limit == 1000
    assert cfg.defaults.explain_gate.mode == "block"
    assert "local_duckdb" in cfg.engines
    engine = cfg.engines["local_duckdb"]
    assert engine.type == "duckdb"
    assert engine.dialect == "duckdb"
    assert engine.allow_file_functions is False


def test_load_config_env_interpolation_and_missing_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
defaults:
  default_limit: 50
  hard_max_limit: 500
  explain_gate:
    mode: "block"
    max_estimated_rows: 250000
engines:
  warehouse:
    type: "starrocks"
    dialect: "starrocks"
    host: "${TEST_SR_HOST}"
    port: 9030
    allowed_schemas: ["analytics"]
    allowed_tables: ["analytics.*"]
    explain_gate:
      mode: "warn"
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.delenv("TEST_SR_HOST", raising=False)
    with pytest.raises(ValueError, match="TEST_SR_HOST"):
        load_config(cfg_file)

    monkeypatch.setenv("TEST_SR_HOST", "sr.internal")
    cfg = load_config(cfg_file)
    engine = cfg.engines["warehouse"]
    assert engine.host == "sr.internal"
    assert engine.port == 9030

    policy = engine.resolve_policy(cfg.defaults)
    assert policy.default_limit == 50
    assert policy.hard_max_limit == 500
    assert policy.explain_gate.mode == "warn"
    assert policy.explain_gate.max_estimated_rows == 250_000


def test_engine_config_rejects_invalid_dialect() -> None:
    with pytest.raises(ValidationError, match="Invalid sqlglot dialect"):
        EngineConfig(type="custom", dialect="not_a_real_dialect")


def test_explain_gate_config_defaults() -> None:
    gate = ExplainGateConfig()
    assert gate.mode == "block"
    assert gate.max_estimated_rows == 1_000_000
    assert gate.block_full_table_scan is True
    assert gate.small_table_row_threshold == 10_000


def test_ast_guard_from_engine_config() -> None:
    defaults = DefaultsConfig(default_limit=20, hard_max_limit=200)
    engine = EngineConfig(
        type="duckdb",
        dialect="duckdb",
        allowed_schemas=["analytics"],
        allowed_tables=["analytics.*"],
        default_limit=15,
    )
    guard = ASTGuard.from_engine_config(engine, defaults)
    res = guard.validate_and_rewrite("SELECT * FROM analytics.orders")
    assert res.applied_limit == 15
    assert res.limit_was_injected is True

    res_clamped = guard.validate_and_rewrite("SELECT * FROM analytics.orders LIMIT 500")
    assert res_clamped.applied_limit == 200
    assert res_clamped.limit_was_clamped is True
