"""Engine-agnostic adapter interface and query/plan result models."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, Field


class TableScanInfo(BaseModel):
    """Metadata describing a single table or file scan inside a query plan."""

    table: str
    scan_type: str
    has_filter: bool = False
    estimated_rows: int | None = None


class PlanAnalysis(BaseModel):
    """Normalized pre-flight EXPLAIN plan analysis across database engines."""

    estimated_rows: int | None = None
    estimated_cost: float | None = None
    has_full_table_scan: bool = False
    scans: list[TableScanInfo] = Field(default_factory=list)
    scanned_tables: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    raw_plan: str | dict[str, Any] = ""


class QueryResult(BaseModel):
    """JSON-serializable execution result returned by an EngineAdapter."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool = False
    execution_ms: float
    executed_sql: str


class EngineAdapter(ABC):
    """Abstract base class implemented by all analytical database adapters."""

    name: str
    sqlglot_dialect: str

    @abstractmethod
    async def connect(self) -> None:
        """Open the underlying database connection and initialize extensions."""

    @abstractmethod
    async def close(self) -> None:
        """Close the underlying database connection and release resources."""

    @abstractmethod
    async def list_tables(self, schema: str | None = None) -> list[dict[str, str]]:
        """List available user tables, optionally filtered by schema."""

    @abstractmethod
    async def describe_table(self, table: str, schema: str | None = None) -> list[dict[str, str]]:
        """Return ordered column metadata for a given table."""

    @abstractmethod
    async def explain(self, sql: str) -> PlanAnalysis:
        """Run a pre-flight EXPLAIN and return a normalized PlanAnalysis."""

    @abstractmethod
    async def execute(
        self,
        sql: str,
        timeout_seconds: int,
        expected_limit: int | None = None,
    ) -> QueryResult:
        """Execute a validated read-only SQL query with timeout enforcement."""
