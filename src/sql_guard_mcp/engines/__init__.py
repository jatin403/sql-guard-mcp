"""Pluggable analytical engine adapters and factory registry."""

from sql_guard_mcp.engines.base import EngineAdapter, PlanAnalysis, QueryResult, TableScanInfo
from sql_guard_mcp.engines.duckdb import DuckDBAdapter
from sql_guard_mcp.engines.registry import AdapterRegistry

__all__ = [
    "AdapterRegistry",
    "DuckDBAdapter",
    "EngineAdapter",
    "PlanAnalysis",
    "QueryResult",
    "TableScanInfo",
]
