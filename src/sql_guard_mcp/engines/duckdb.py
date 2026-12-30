"""DuckDB EngineAdapter with JSON EXPLAIN tree parsing and timeout cancellation."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from typing import Any
from uuid import UUID

import duckdb

from sql_guard_mcp.config import EngineConfig
from sql_guard_mcp.engines.base import EngineAdapter, PlanAnalysis, QueryResult, TableScanInfo

logger = logging.getLogger(__name__)

_CARDINALITY_RE = re.compile(r"~?\s*(\d+)")


def _serialize_value(value: Any) -> Any:
    """Convert non-JSON-native Python values returned by DuckDB into safe JSON types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    return str(value)


def _parse_estimated_rows(raw_value: Any) -> int | None:
    """Parse DuckDB estimated cardinality values such as ``'~16667'`` or ``'50000'``."""
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, (int, float)):
        return int(raw_value)
    text = str(raw_value).replace(",", "").strip()
    if not text:
        return None
    match = _CARDINALITY_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _parse_extra_info_string(raw_info: str) -> dict[str, Any]:
    """Parse legacy DuckDB string ``extra_info`` lines into a key/value dictionary."""
    info: dict[str, Any] = {}
    for line in raw_info.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            info[key.strip()] = val.strip()
        elif stripped.startswith("Filters:"):
            info["Filters"] = stripped.removeprefix("Filters:").strip()
        elif "Table" not in info and not stripped.startswith("["):
            info["Table"] = stripped
    return info


def _normalize_extra_info(extra_info: Any) -> dict[str, Any]:
    """Normalize DuckDB operator ``extra_info`` (dict or string) to a dictionary."""
    if isinstance(extra_info, dict):
        return extra_info
    if isinstance(extra_info, str):
        return _parse_extra_info_string(extra_info)
    return {}


def _extract_table_name(info: dict[str, Any], scan_type: str) -> str:
    """Extract a readable table or table-function name from scan ``extra_info``."""
    for key in ("Table", "Function", "Path"):
        raw = info.get(key)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return scan_type.lower()


def _has_nonempty_filter(info: dict[str, Any]) -> bool:
    """Return True if DuckDB scan ``extra_info`` contains a non-empty filter predicate."""
    for key in ("Filters", "Filter"):
        val = info.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            if val.strip():
                return True
        elif isinstance(val, (list, tuple, dict)):
            if bool(val):
                return True
        elif bool(val):
            return True
    return False


def _walk_plan_nodes(
    node: dict[str, Any],
    *,
    has_parent_filter: bool,
    scans: list[TableScanInfo],
    node_cardinalities: list[int],
) -> None:
    """Recursively walk DuckDB physical plan JSON nodes to collect scan metadata."""
    op_name = str(node.get("name", "")).strip()
    op_upper = op_name.upper()
    info = _normalize_extra_info(node.get("extra_info"))

    est_rows = _parse_estimated_rows(
        info.get("Estimated Cardinality")
        if "Estimated Cardinality" in info
        else info.get("estimated_cardinality")
    )
    if est_rows is not None:
        node_cardinalities.append(est_rows)

    if "SCAN" in op_upper:
        is_index_scan = "INDEX" in op_upper
        has_filter = is_index_scan or has_parent_filter or _has_nonempty_filter(info)
        table_name = _extract_table_name(info, op_upper)
        scans.append(
            TableScanInfo(
                table=table_name,
                scan_type=op_upper,
                has_filter=has_filter,
                estimated_rows=est_rows,
            )
        )

    next_parent_filter = op_upper == "FILTER"
    children = node.get("children")
    if isinstance(children, list):
        for child in children:
            if isinstance(child, dict):
                _walk_plan_nodes(
                    child,
                    has_parent_filter=next_parent_filter,
                    scans=scans,
                    node_cardinalities=node_cardinalities,
                )


def _parse_physical_plan(raw_plan: str | dict[str, Any] | list[Any]) -> PlanAnalysis:
    """Convert a parsed DuckDB JSON physical plan into a normalized ``PlanAnalysis``."""
    parsed: Any = raw_plan
    if isinstance(raw_plan, str):
        parsed = json.loads(raw_plan)

    roots: list[dict[str, Any]]
    if isinstance(parsed, list):
        roots = [item for item in parsed if isinstance(item, dict)]
        raw_out: str | dict[str, Any] = {"physical_plan": parsed}
    elif isinstance(parsed, dict):
        roots = [parsed]
        raw_out = parsed
    else:
        return PlanAnalysis(raw_plan=str(raw_plan))

    scans: list[TableScanInfo] = []
    node_cardinalities: list[int] = []

    for root in roots:
        _walk_plan_nodes(
            root,
            has_parent_filter=False,
            scans=scans,
            node_cardinalities=node_cardinalities,
        )

    scanned_tables: list[str] = []
    seen_tables: set[str] = set()
    for scan in scans:
        if scan.table not in seen_tables:
            seen_tables.add(scan.table)
            scanned_tables.append(scan.table)

    scan_cards = [s.estimated_rows for s in scans if s.estimated_rows is not None]
    if scan_cards:
        estimated_rows: int | None = max(scan_cards)
    elif node_cardinalities:
        estimated_rows = max(node_cardinalities)
    else:
        estimated_rows = None

    has_full_table_scan = any(not s.has_filter for s in scans)

    return PlanAnalysis(
        estimated_rows=estimated_rows,
        has_full_table_scan=has_full_table_scan,
        scans=scans,
        scanned_tables=scanned_tables,
        raw_plan=raw_out,
    )


class DuckDBAdapter(EngineAdapter):
    """Async-safe DuckDB adapter serialized with a per-connection lock."""

    def __init__(self, name: str, config: EngineConfig) -> None:
        self.name = name
        self.config = config
        self.sqlglot_dialect = config.dialect
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._lock = asyncio.Lock()

    def _require_connection(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            raise RuntimeError(
                f"DuckDB engine '{self.name}' is not connected. Call connect() first."
            )
        return self._conn

    async def connect(self) -> None:
        """Open the DuckDB connection and best-effort load configured extensions."""
        async with self._lock:
            if self._conn is not None:
                return
            self._conn = await asyncio.to_thread(self._connect_sync)

    def _connect_sync(self) -> duckdb.DuckDBPyConnection:
        database = self.config.database or ":memory:"
        read_only = self.config.read_only

        if database == ":memory:" and read_only:
            logger.debug(
                "Engine '%s': forcing read_only=False because DuckDB disallows read_only=True on ':memory:'.",
                self.name,
            )
            read_only = False

        conn = duckdb.connect(database=database, read_only=read_only)

        for ext in self.config.extensions:
            clean_ext = ext.strip()
            if not clean_ext:
                continue
            try:
                conn.execute(f"LOAD {clean_ext};")
            except duckdb.Error as exc:
                logger.warning(
                    "Engine '%s': failed to load DuckDB extension '%s' (%s). Continuing startup.",
                    self.name,
                    clean_ext,
                    exc,
                )

        return conn

    async def close(self) -> None:
        """Close the DuckDB connection if open."""
        async with self._lock:
            if self._conn is None:
                return
            conn = self._conn
            self._conn = None
            await asyncio.to_thread(conn.close)

    async def list_tables(self, schema: str | None = None) -> list[dict[str, str]]:
        """List user tables from ``information_schema.tables``."""
        async with self._lock:
            conn = self._require_connection()
            return await asyncio.to_thread(self._list_tables_sync, conn, schema)

    @staticmethod
    def _list_tables_sync(
        conn: duckdb.DuckDBPyConnection,
        schema: str | None,
    ) -> list[dict[str, str]]:
        if schema is not None:
            cursor = conn.execute(
                """
                SELECT table_schema, table_name, table_type
                FROM information_schema.tables
                WHERE table_schema = ?
                  AND table_schema NOT IN ('information_schema', 'pg_catalog')
                ORDER BY table_schema, table_name
                """,
                [schema],
            )
        else:
            cursor = conn.execute(
                """
                SELECT table_schema, table_name, table_type
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                ORDER BY table_schema, table_name
                """
            )
        return [
            {"schema": str(row[0]), "table": str(row[1]), "type": str(row[2])}
            for row in cursor.fetchall()
        ]

    async def describe_table(self, table: str, schema: str | None = None) -> list[dict[str, str]]:
        """Return ordered column metadata for ``table`` (supports ``schema.table``)."""
        resolved_schema = schema
        resolved_table = table.strip()
        if "." in resolved_table:
            parts = resolved_table.split(".", 1)
            resolved_schema = parts[0].strip()
            resolved_table = parts[1].strip()
        if not resolved_schema:
            resolved_schema = self.config.default_schema

        async with self._lock:
            conn = self._require_connection()
            return await asyncio.to_thread(
                self._describe_table_sync, conn, resolved_schema, resolved_table
            )

    @staticmethod
    def _describe_table_sync(
        conn: duckdb.DuckDBPyConnection,
        schema: str,
        table: str,
    ) -> list[dict[str, str]]:
        cursor = conn.execute(
            """
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = ? AND table_name = ?
            ORDER BY ordinal_position
            """,
            [schema, table],
        )
        return [
            {"column": str(row[0]), "type": str(row[1]), "nullable": str(row[2])}
            for row in cursor.fetchall()
        ]

    async def explain(self, sql: str) -> PlanAnalysis:
        """Execute ``EXPLAIN (FORMAT JSON)`` and return a normalized ``PlanAnalysis``."""
        async with self._lock:
            conn = self._require_connection()
            return await asyncio.to_thread(self._explain_sync, conn, sql)

    @staticmethod
    def _explain_sync(conn: duckdb.DuckDBPyConnection, sql: str) -> PlanAnalysis:
        rows = conn.execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchall()
        physical_plan_json: str | None = None
        for row in rows:
            if row and str(row[0]).strip().lower() == "physical_plan":
                physical_plan_json = str(row[1])
                break

        if physical_plan_json is None:
            raw_fallback = "\n".join(f"{r[0]}: {r[1]}" for r in rows if len(r) >= 2)
            return PlanAnalysis(
                warnings=["DuckDB EXPLAIN did not return a physical_plan JSON entry."],
                raw_plan=raw_fallback,
            )

        return _parse_physical_plan(physical_plan_json)

    async def execute(
        self,
        sql: str,
        timeout_seconds: int,
        expected_limit: int | None = None,
    ) -> QueryResult:
        """Execute ``sql`` in a worker thread with timeout cancellation via ``interrupt()``."""
        async with self._lock:
            conn = self._require_connection()
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._execute_sync, conn, sql, expected_limit),
                    timeout=timeout_seconds,
                )
            except TimeoutError as exc:
                conn.interrupt()
                raise TimeoutError(
                    f"Query on DuckDB engine '{self.name}' timed out after {timeout_seconds}s."
                ) from exc

    @staticmethod
    def _execute_sync(
        conn: duckdb.DuckDBPyConnection,
        sql: str,
        expected_limit: int | None,
    ) -> QueryResult:
        start = time.perf_counter()
        cursor = conn.execute(sql)
        description = cursor.description or []
        columns = [str(col[0]) for col in description]
        raw_rows = cursor.fetchall()
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        rows = [[_serialize_value(val) for val in row] for row in raw_rows]
        truncated = expected_limit is not None and len(rows) >= expected_limit

        return QueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            execution_ms=round(elapsed_ms, 3),
            executed_sql=sql,
        )
