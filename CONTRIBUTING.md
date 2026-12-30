# Contributing to sql-guard-mcp

Thanks for your interest in contributing! This project targets **Python 3.13+** and uses `uv`, `pytest`, and `ruff`.

## Local Development Setup

```bash
git clone https://github.com/jatin403/sql-guard-mcp.git
cd sql-guard-mcp
uv sync --extra dev
uv run python examples/seed_duckdb.py
uv run ruff check src tests examples
uv run pytest -v
```

## Adding a New Engine Adapter

The AST guardrail pipeline (`ASTGuard`), `EXPLAIN` gate evaluator (`evaluate_explain_gate`), audit telemetry (`AuditLogger`), and FastMCP server (`SQLGuardRuntime`) are all engine-agnostic. Adding a new engine takes three steps:

1. **Create an adapter module** under `src/sql_guard_mcp/engines/<engine>.py` subclassing `EngineAdapter` from `src/sql_guard_mcp/engines/base.py`:
   - Accept `(self, name: str, config: EngineConfig)` in `__init__`, setting `self.name = name` and `self.sqlglot_dialect = config.dialect`.
   - Implement `connect()`, `close()`, `list_tables(schema=None)`, `describe_table(table, schema=None)`, `explain(sql) -> PlanAnalysis`, and `execute(sql, timeout_seconds, expected_limit=None) -> QueryResult`.
   - Ensure `execute()` converts non-JSON-native types (e.g., `Decimal`, dates, `UUID`, `bytes`) into JSON-serializable values.
   - Ensure `explain()` populates `TableScanInfo` entries (`table`, `scan_type`, `has_filter`, `estimated_rows`) so the `small_table_row_threshold` exemption works accurately across joins.
   - Never write logs to `stdout`; use Python's `logging` module (configured to `stderr` by `server.py`).

2. **Register the adapter** in `AdapterRegistry` (`src/sql_guard_mcp/engines/registry.py`):
   - Add an entry to `self._factories` (or call `registry.register("<type>", MyAdapter)`), keeping optional driver imports lazy so users without that engine extra can still run the server.

3. **Add tests and optional dependency group**:
   - Add unit/integration tests under `tests/test_<engine>_adapter.py` covering metadata, `explain()` parsing, JSON-safe execution, and `AdapterRegistry` creation.
   - Add an optional dependency entry under `[project.optional-dependencies]` in `pyproject.toml` if the adapter requires a third-party driver.

## Pull Request Checklist

- All new code passes `uv run ruff check src tests examples`.
- Tests pass with `uv run pytest -v`.
- No diagnostic or logging output is written to `stdout`.
