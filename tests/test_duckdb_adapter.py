"""Integration tests for DuckDBAdapter and AdapterRegistry."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from sql_guard_mcp.config import AppConfig, EngineConfig
from sql_guard_mcp.engines.duckdb import DuckDBAdapter, _parse_physical_plan, _serialize_value
from sql_guard_mcp.engines.registry import AdapterRegistry

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
if str(EXAMPLES_DIR) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_DIR))

from seed_duckdb import seed_database


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_sample.duckdb"
    seed_database(db_path, parquet_path=None)
    return db_path


@pytest.fixture
async def adapter(seeded_db: Path) -> DuckDBAdapter:
    cfg = EngineConfig(
        type="duckdb",
        dialect="duckdb",
        database=str(seeded_db),
        read_only=True,
        extensions=["parquet", "nonexistent_ext_for_graceful_warning"],
        allowed_schemas=["main", "analytics"],
        allowed_tables=["main.*", "analytics.*"],
    )
    eng = DuckDBAdapter("test_duckdb", cfg)
    await eng.connect()
    try:
        yield eng
    finally:
        await eng.close()


async def test_connect_memory_forces_read_write() -> None:
    cfg = EngineConfig(type="duckdb", dialect="duckdb", database=":memory:", read_only=True)
    eng = DuckDBAdapter("mem", cfg)
    await eng.connect()
    try:
        res = await eng.execute("SELECT 1 AS x", timeout_seconds=5)
        assert res.rows == [[1]]
    finally:
        await eng.close()


async def test_list_tables_and_describe_table(adapter: DuckDBAdapter) -> None:
    all_tables = await adapter.list_tables()
    pairs = {(t["schema"], t["table"]) for t in all_tables}
    assert ("main", "dim_regions") in pairs
    assert ("analytics", "customers") in pairs
    assert ("analytics", "orders") in pairs
    assert ("secret", "payroll") in pairs
    assert all(t["schema"] not in ("information_schema", "pg_catalog") for t in all_tables)

    analytics_tables = await adapter.list_tables(schema="analytics")
    assert {t["table"] for t in analytics_tables} == {"customers", "orders"}

    cols_qualified = await adapter.describe_table("analytics.orders")
    cols_split = await adapter.describe_table("orders", schema="analytics")
    assert cols_qualified == cols_split
    assert [c["column"] for c in cols_qualified] == [
        "order_id",
        "customer_id",
        "region_id",
        "order_date",
        "status",
        "amount",
    ]


async def test_explain_unfiltered_vs_filtered_orders(adapter: DuckDBAdapter) -> None:
    unfiltered = await adapter.explain("SELECT * FROM analytics.orders LIMIT 100")
    assert unfiltered.has_full_table_scan is True
    assert unfiltered.estimated_rows is not None
    assert unfiltered.estimated_rows >= 50_000
    assert any(
        s.scan_type == "SEQ_SCAN" and not s.has_filter and "orders" in s.table
        for s in unfiltered.scans
    )
    assert len(unfiltered.scanned_tables) == 1

    filtered = await adapter.explain(
        "SELECT * FROM analytics.orders WHERE status = 'completed' LIMIT 100"
    )
    assert filtered.has_full_table_scan is False
    assert any(
        s.scan_type == "SEQ_SCAN" and s.has_filter and "orders" in s.table
        for s in filtered.scans
    )


async def test_execute_json_serializable_and_truncated(adapter: DuckDBAdapter) -> None:
    sql = (
        "SELECT order_id, order_date, amount, status "
        "FROM analytics.orders ORDER BY order_id LIMIT 25"
    )
    result = await adapter.execute(sql, timeout_seconds=10, expected_limit=25)
    assert result.row_count == 25
    assert result.truncated is True
    assert result.execution_ms >= 0
    assert result.executed_sql == sql
    # Must serialize cleanly to JSON (date -> ISO string, Decimal -> float)
    encoded = json.dumps(result.model_dump())
    decoded = json.loads(encoded)
    assert decoded["row_count"] == 25
    assert isinstance(decoded["rows"][0][1], str)
    assert isinstance(decoded["rows"][0][2], float)

    small = await adapter.execute(
        "SELECT * FROM main.dim_regions LIMIT 100", timeout_seconds=10, expected_limit=100
    )
    assert small.row_count == 10
    assert small.truncated is False


def test_serialize_value_handles_special_types() -> None:
    sample_uuid = UUID("12345678-1234-5678-1234-567812345678")
    assert _serialize_value(Decimal("12.50")) == 12.5
    assert _serialize_value(sample_uuid) == str(sample_uuid)
    assert isinstance(_serialize_value(b"\x01\x02"), str)


def test_parse_physical_plan_legacy_string_extra_info_and_parent_filter() -> None:
    legacy_plan = {
        "name": "FILTER",
        "children": [
            {
                "name": "SEQ_SCAN",
                "extra_info": "orders\nEstimated Cardinality: ~42000",
                "children": [],
            }
        ],
    }
    analysis = _parse_physical_plan(legacy_plan)
    assert analysis.estimated_rows == 42_000
    assert analysis.has_full_table_scan is False
    assert analysis.scans[0].table == "orders"
    assert analysis.scans[0].has_filter is True


def test_adapter_registry_create_and_reject_unknown() -> None:
    registry = AdapterRegistry()
    app_cfg = AppConfig(
        engines={
            "local": EngineConfig(type="duckdb", dialect="duckdb", database=":memory:"),
        }
    )
    adapters = registry.create_all(app_cfg)
    assert isinstance(adapters["local"], DuckDBAdapter)
    assert adapters["local"].sqlglot_dialect == "duckdb"

    bad_cfg = EngineConfig(type="unknown_engine", dialect="duckdb")
    with pytest.raises(ValueError, match="duckdb"):
        registry.create("bad", bad_cfg)
