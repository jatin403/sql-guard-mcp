# sql-guard-mcp

An open-source, **guardrailed multi-engine analytical MCP server** built with Python, [FastMCP](https://github.com/jlowin/fastmcp), and [sqlglot](https://github.com/tobymao/sqlglot).

Give AI agents safe, read-only analytical access to your databases without risking destructive queries, unauthorized table access, or runaway full-table scans.

---

## Core Features (v0.1)

- **Dialect-Aware SQL AST Guardrails (`sqlglot`)**
  - Enforces single-statement, read-only execution (`SELECT` / set operations only — no DDL, DML, `SELECT INTO`, or stacked queries).
  - CTE-aware table & schema allowlists (`allowed_schemas`, `allowed_tables` with glob support).
  - Automatic `LIMIT` injection and hard-cap clamping, emitted in the target engine's native SQL dialect.
- **Pre-Flight `EXPLAIN` Cost & Scan Gate**
  - Analyzes query plans before execution to catch full-table scans and high estimated row counts.
  - Configurable per engine (`off` | `warn` | `block`) with a small-table exemption so dimension lookups aren't falsely blocked.
- **Pluggable Multi-Engine Architecture**
  - Ships with **DuckDB** (+ Parquet/Iceberg extensions) out of the box for 30-second local testing.
  - Clean `EngineAdapter` interface and YAML-driven registry designed for drop-in adapters.

---

## Engine Support & Roadmap

| Engine | Dialect (`sqlglot`) | Status |
| :--- | :--- | :--- |
| **DuckDB** (+ Parquet/Iceberg) | `duckdb` | ✅ v0.1 (Included) |
| **StarRocks** | `starrocks` | 🚧 Planned (v0.2) |
| **Amazon Redshift** | `redshift` | 🚧 Planned (v0.2) |
| **Microsoft SQL Server** | `tsql` | 🚧 Planned (v0.2) |
| **Oracle** | `oracle` | 🚧 Planned (v0.2) |

---

## Quickstart (Local DuckDB)

### 1. Install dependencies
Requires Python 3.13+ and [`uv`](https://docs.astral.sh/uv/).

```bash
clone the repo
cd sql-guard-mcp
uv sync --extra dev