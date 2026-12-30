"""End-to-end tests for AuditLogger and FastMCP server tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from sql_guard_mcp.config import AppConfig, DefaultsConfig, EngineConfig, ExplainGateConfig
from sql_guard_mcp.server import create_server
from sql_guard_mcp.telemetry import AuditEvent, AuditLogger, hash_sql

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
if str(EXAMPLES_DIR) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_DIR))

from seed_duckdb import seed_database


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "server_test.duckdb"
    seed_database(db_path, parquet_path=None)
    return db_path


@pytest.fixture
def server_config(seeded_db: Path) -> AppConfig:
    return AppConfig(
        defaults=DefaultsConfig(
            default_limit=100,
            hard_max_limit=1000,
            query_timeout_seconds=15,
            explain_gate=ExplainGateConfig(
                mode="block",
                max_estimated_rows=1_000_000,
                block_full_table_scan=True,
                small_table_row_threshold=10_000,
            ),
        ),
        engines={
            "local_duckdb": EngineConfig(
                type="duckdb",
                dialect="duckdb",
                database=str(seeded_db),
                read_only=True,
                extensions=["parquet"],
                allow_file_functions=False,
                default_schema="main",
                allowed_schemas=["main", "analytics"],
                allowed_tables=["main.*", "analytics.*"],
            )
        },
    )


async def test_list_engines_and_metadata_allowlist(server_config: AppConfig) -> None:
    events: list[AuditEvent] = []
    mcp = create_server(server_config, audit_logger=AuditLogger(sink=events))

    async with Client(mcp) as client:
        engines_res = (await client.call_tool("list_engines", {})).data
        assert len(engines_res["engines"]) == 1
        eng = engines_res["engines"][0]
        assert eng["name"] == "local_duckdb"
        assert eng["type"] == "duckdb"
        assert eng["dialect"] == "duckdb"
        assert eng["allowed_schemas"] == ["main", "analytics"]
        assert eng["default_limit"] == 100
        assert eng["hard_max_limit"] == 1000
        assert eng["explain_gate"]["mode"] == "block"

        tables_res = (await client.call_tool("list_tables", {"engine": "local_duckdb"})).data
        table_pairs = {(t["schema"], t["table"]) for t in tables_res["tables"]}
        assert ("main", "dim_regions") in table_pairs
        assert ("analytics", "customers") in table_pairs
        assert ("analytics", "orders") in table_pairs
        assert ("secret", "payroll") not in table_pairs

        desc_ok = (
            await client.call_tool(
                "describe_table",
                {"engine": "local_duckdb", "table": "analytics.orders"},
            )
        ).data
        assert desc_ok["schema"] == "analytics"
        assert desc_ok["table"] == "orders"
        assert [c["column"] for c in desc_ok["columns"]] == [
            "order_id",
            "customer_id",
            "region_id",
            "order_date",
            "status",
            "amount",
        ]

        desc_blocked = (
            await client.call_tool(
                "describe_table",
                {"engine": "local_duckdb", "table": "secret.payroll"},
            )
        ).data
        assert desc_blocked["error"] == "guardrail_violation"
        assert desc_blocked["rule"] == "table_allowlist"
        assert any(e.event == "metadata_blocked" and e.verdict == "blocked" for e in events)


async def test_explain_query_verdicts(server_config: AppConfig) -> None:
    events: list[AuditEvent] = []
    mcp = create_server(server_config, audit_logger=AuditLogger(sink=events))

    async with Client(mcp) as client:
        blocked = (
            await client.call_tool(
                "explain_query",
                {"engine": "local_duckdb", "sql": "SELECT * FROM analytics.orders"},
            )
        ).data
        assert blocked["gate_mode"] == "block"
        assert blocked["gate_verdict"] == "block"
        assert blocked["blocking_reason"] is not None
        assert blocked["suggestion"] is not None
        assert "LIMIT 100" in blocked["rewritten_sql"].upper()

        passed = (
            await client.call_tool(
                "explain_query",
                {
                    "engine": "local_duckdb",
                    "sql": "SELECT * FROM analytics.orders WHERE status = 'completed'",
                },
            )
        ).data
        assert passed["gate_mode"] == "block"
        assert passed["gate_verdict"] == "pass"
        assert passed["blocking_reason"] is None

    assert [e.event for e in events] == ["explain_executed", "explain_executed"]
    assert events[0].verdict == "blocked"
    assert events[0].rule == "explain_gate"
    assert events[1].verdict == "allowed"


async def test_query_happy_path_and_small_table_exemption(server_config: AppConfig) -> None:
    events: list[AuditEvent] = []
    mcp = create_server(server_config, audit_logger=AuditLogger(sink=events))

    async with Client(mcp) as client:
        sql = "SELECT order_id, status, amount FROM analytics.orders WHERE status = 'completed'"
        res = (
            await client.call_tool("query", {"engine": "local_duckdb", "sql": sql})
        ).data
        assert res["engine"] == "local_duckdb"
        assert res["columns"] == ["order_id", "status", "amount"]
        assert res["row_count"] == 100
        assert res["truncated"] is True
        assert res["execution_ms"] >= 0
        assert "LIMIT 100" in res["executed_sql"].upper()
        assert len(res["rows"]) == 100

        small_res = (
            await client.call_tool(
                "query",
                {"engine": "local_duckdb", "sql": "SELECT * FROM main.dim_regions"},
            )
        ).data
        assert small_res["row_count"] == 10
        assert small_res["truncated"] is False

    assert len(events) == 2
    assert events[0].event == "query_executed"
    assert events[0].verdict == "allowed"
    assert events[0].query_hash == hash_sql(sql)
    assert events[0].row_count == 100
    assert events[0].execution_ms is not None
    assert events[1].event == "query_executed"
    assert events[1].verdict == "allowed"


@pytest.mark.parametrize(
    ("sql", "expected_rule"),
    [
        ("DROP TABLE analytics.orders", "read_only_only"),
        ("SELECT * FROM secret.payroll", "table_allowlist"),
        ("SELECT * FROM analytics.orders", "explain_gate"),
    ],
)
async def test_query_guardrail_blocks_and_audits(
    server_config: AppConfig,
    sql: str,
    expected_rule: str,
) -> None:
    events: list[AuditEvent] = []
    mcp = create_server(server_config, audit_logger=AuditLogger(sink=events))

    async with Client(mcp) as client:
        res = (await client.call_tool("query", {"engine": "local_duckdb", "sql": sql})).data
        assert res["error"] == "guardrail_violation"
        assert res["rule"] == expected_rule
        assert res["suggestion"] is not None

    assert len(events) == 1
    assert events[0].event == "query_blocked"
    assert events[0].verdict == "blocked"
    assert events[0].rule == expected_rule
    assert events[0].query_hash == hash_sql(sql)


async def test_query_unknown_engine_error(server_config: AppConfig) -> None:
    mcp = create_server(server_config, audit_logger=AuditLogger(sink=[]))

    async with Client(mcp) as client:
        res = (await client.call_tool("query", {"engine": "missing_db", "sql": "SELECT 1"})).data
        assert res["error"] == "unknown_engine"
        assert res["available_engines"] == ["local_duckdb"]


def test_audit_logger_writes_valid_json_to_stderr_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    audit = AuditLogger(logger_name="sql_guard_mcp.audit.test_stderr")
    event = AuditEvent(
        event="query_executed",
        engine="local_duckdb",
        dialect="duckdb",
        query_hash=hash_sql("SELECT 1"),
        original_sql="SELECT 1",
        rewritten_sql="SELECT 1 LIMIT 100",
        verdict="allowed",
        row_count=1,
        execution_ms=0.5,
    )
    audit.log(event)

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["event"] == "query_executed"
    assert payload["engine"] == "local_duckdb"
    assert payload["verdict"] == "allowed"
    assert payload["query_hash"] == hash_sql("SELECT 1")
