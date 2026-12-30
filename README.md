# sql-guard-mcp

[![CI](https://github.com/jatin403/sql-guard-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/jatin403/sql-guard-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/sql-guardrail-mcp.svg)](https://pypi.org/project/sql-guardrail-mcp/)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP-purple.svg)](https://github.com/jlowin/fastmcp)

An open-source, **guardrailed multi-engine analytical MCP server** built with Python, [FastMCP](https://github.com/jlowin/fastmcp), and [sqlglot](https://github.com/tobymao/sqlglot).

Give AI agents safe, read-only analytical access to your databases without risking destructive queries, unauthorized table access, or runaway full-table scans.

```mermaid
flowchart LR
    A[AI Agent / MCP Client] --> B[FastMCP Server]
    B --> C[1. sqlglot AST Guard<br/>Read-Only • Allowlist • LIMIT]
    C -->|Violation| X[Structured JSON Error<br/>+ Self-Correction Hint]
    C -->|Rewritten SQL| D[2. Pre-Flight EXPLAIN Gate<br/>Full-Scan & Row Thresholds]
    D -->|Violation| X
    D -->|Approved| E[3. EngineAdapter<br/>DuckDB • StarRocks • Redshift • TSQL • Oracle]
    E --> F[JSON Results + stderr Audit Log]
```

---

## Core Features (v0.1)

- **Dialect-Aware SQL AST Guardrails (`sqlglot`)**
  - Enforces single-statement, read-only execution (`SELECT` / set operations only — no DDL, DML, `SELECT INTO`, data-modifying CTEs, or stacked queries).
  - Blocks file/system table functions (`read_csv`, `read_parquet`, `glob`, etc.) and direct string-literal file paths unless explicitly enabled.
  - CTE-aware table & schema allowlists (`allowed_schemas`, `allowed_tables` with glob support).
  - Automatic `LIMIT` injection and hard-cap clamping, emitted in the target engine's native SQL dialect.
- **Pre-Flight `EXPLAIN` Cost & Scan Gate**
  - Analyzes query plans before execution to catch unfiltered full-table scans and high estimated row counts.
  - Configurable per engine (`off` | `warn` | `block`) with a per-table `small_table_row_threshold` exemption so dimension lookups aren't falsely blocked.
- **Structured Audit Telemetry (`stderr` JSON-lines)**
  - Every executed, blocked, or errored query (and blocked metadata request) emits a structured JSON audit record to `stderr`, keeping `stdout` strictly reserved for MCP stdio JSON-RPC.
- **Pluggable Multi-Engine Architecture**
  - Ships with **DuckDB** (+ Parquet/Iceberg extensions) out of the box for 30-second local testing.
  - Clean `EngineAdapter` interface and YAML-driven `AdapterRegistry` designed for drop-in adapters.

---

## Engine Support & Roadmap

| Engine | Dialect (`sqlglot`) | Status |
| :--- | :--- | :--- |
| **DuckDB** (+ Parquet/Iceberg) | `duckdb` | Included (v0.1) |
| **StarRocks** | `starrocks` | Planned (v0.2) |
| **Amazon Redshift** | `redshift` | Planned (v0.2) |
| **Microsoft SQL Server** | `tsql` | Planned (v0.2) |
| **Oracle** | `oracle` | Planned (v0.2) |

---

## 30-Second Quickstart (Local DuckDB)

Requires **Python 3.13+** and [`uv`](https://docs.astral.sh/uv/).

### Run from source (with seeded demo DB)

```bash
git clone [https://github.com/jatin403/sql-guard-mcp.git](https://github.com/jatin403/sql-guard-mcp.git)
cd sql-guard-mcp
uv sync --extra dev
uv run python examples/seed_duckdb.py
uv run sql-guard-mcp --config examples/duckdb_local.yaml
```

The demo config ([examples/duckdb_local.yaml](examples/duckdb_local.yaml)) runs out of the box with zero edits against the seeded database (`main.dim_regions`, `analytics.customers`, `analytics.orders`, and restricted `secret.payroll`). For your own database, copy [config.example.yaml](config.example.yaml) and pass `--config path/to/config.yaml` (or set `SQL_GUARD_CONFIG`).

### Or run directly from PyPI (`uvx`)

```bash
uvx sql-guardrail-mcp --config /path/to/config.yaml
```

### Test with MCP Inspector

```bash
npx @modelcontextprotocol/inspector -- uv run sql-guard-mcp --config examples/duckdb_local.yaml
```

### Example MCP Client Configuration

```json
{
  "mcpServers": {
    "sql-guard-mcp": {
      "command": "uvx",
      "args": [
        "sql-guardrail-mcp",
        "--config",
        "/absolute/path/to/config.yaml"
      ]
    }
  }
}
```

---

## MCP Tools

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `list_engines` | *(none)* | Lists configured engines with dialect, allowed schemas, limits, and `explain_gate.mode`. |
| `list_tables` | `engine`, `schema?` | Lists tables filtered strictly by the engine's schema and table allowlists. |
| `describe_table` | `engine`, `table`, `schema?` | Validates allowlist access (auditing denials), then returns column names, types, and nullability. |
| `explain_query` | `engine`, `sql` | Validates SQL, runs `EXPLAIN`, and returns `gate_verdict` (`pass` / `warn` / `block`), plan details, warnings, and suggestions without executing. |
| `query` | `engine`, `sql` | Runs the full pipeline (`ASTGuard` -> `EXPLAIN` gate -> timeout-enforced execution) and returns JSON-safe rows plus audit telemetry. |

---

## Example Guardrail Response

Instead of leaking raw database errors or executing dangerous SQL, blocked queries return structured JSON so the LLM understands **why** the query was rejected and **how** to fix it:

```json
{
  "error": "guardrail_violation",
  "rule": "explain_gate",
  "message": "Query blocked by EXPLAIN gate: Unfiltered SEQ_SCAN on 'sample.analytics.orders' (~50,000 estimated rows).",
  "suggestion": "Add selective WHERE filters, partition predicates, or tighter time ranges to reduce scanned rows before retrying."
}
```

---

## Development & Tests

```bash
uv run pytest -v
uv run ruff check src tests examples
```

The test suite covers dialect-aware SQL bypass attempts (stacked queries, DDL/DML, `SELECT INTO`, data-modifying CTEs, file-function access, CTE allowlist shadowing), `EXPLAIN` scan gating, and end-to-end FastMCP tool execution.

---

## Adding a New Engine Adapter

Want to contribute StarRocks, Redshift, SQL Server, or Oracle support? See [CONTRIBUTING.md](CONTRIBUTING.md) for the full guide. In short, implement `EngineAdapter` and register it with `AdapterRegistry`:

```python
from sql_guard_mcp.config import EngineConfig
from sql_guard_mcp.engines.base import EngineAdapter, PlanAnalysis, QueryResult
from sql_guard_mcp.engines.registry import AdapterRegistry


class MyEngineAdapter(EngineAdapter):
    def __init__(self, name: str, config: EngineConfig) -> None:
        self.name = name
        self.config = config
        self.sqlglot_dialect = config.dialect

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def list_tables(self, schema: str | None = None) -> list[dict[str, str]]: ...
    async def describe_table(self, table: str, schema: str | None = None) -> list[dict[str, str]]: ...
    async def explain(self, sql: str) -> PlanAnalysis: ...
    async def execute(
        self, sql: str, timeout_seconds: int, expected_limit: int | None = None
    ) -> QueryResult: ...


registry = AdapterRegistry()
registry.register("my_engine", MyEngineAdapter)
```

---

## License

MIT — see [LICENSE](LICENSE).
