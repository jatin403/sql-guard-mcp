"""Idempotent seed script creating a sample DuckDB database and Parquet file."""

from __future__ import annotations

from pathlib import Path

import duckdb

EXAMPLES_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = EXAMPLES_DIR / "sample.duckdb"
DEFAULT_PARQUET_PATH = EXAMPLES_DIR / "orders_sample.parquet"


def seed_database(db_path: Path, parquet_path: Path | None = None) -> None:
    """Recreate ``db_path`` with sample schemas/tables and optionally export Parquet."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    wal_path = Path(f"{db_path}.wal")
    if wal_path.exists():
        wal_path.unlink()

    conn = duckdb.connect(database=str(db_path), read_only=False)
    try:
        conn.execute("CREATE SCHEMA IF NOT EXISTS analytics;")
        conn.execute("CREATE SCHEMA IF NOT EXISTS secret;")

        # 10-row dimension table (exercises small_table_row_threshold exemption)
        conn.execute(
            """
            CREATE TABLE main.dim_regions AS
            SELECT
                CAST(i AS INTEGER) AS region_id,
                'region_' || CAST(i AS VARCHAR) AS region_name,
                CASE WHEN i < 5 THEN 'amer' ELSE 'emea' END AS geo
            FROM range(1, 11) AS t(i);
            """
        )

        # 2,000-row customer table
        conn.execute(
            """
            CREATE TABLE analytics.customers AS
            SELECT
                CAST(i AS INTEGER) AS customer_id,
                'customer_' || CAST(i AS VARCHAR) AS customer_name,
                CAST(((i - 1) % 10) + 1 AS INTEGER) AS region_id,
                CASE
                    WHEN i % 10 = 0 THEN 'enterprise'
                    WHEN i % 3 = 0 THEN 'mid_market'
                    ELSE 'smb'
                END AS segment,
                DATE '2023-01-01' + CAST(i % 730 AS INTEGER) AS signup_date
            FROM range(1, 2001) AS t(i);
            """
        )

        # 50,000-row orders fact table (triggers full-table scan gate when unfiltered)
        conn.execute(
            """
            CREATE TABLE analytics.orders AS
            SELECT
                CAST(i AS INTEGER) AS order_id,
                CAST(((i - 1) % 2000) + 1 AS INTEGER) AS customer_id,
                CAST(((i - 1) % 10) + 1 AS INTEGER) AS region_id,
                DATE '2024-01-01' + CAST(i % 365 AS INTEGER) AS order_date,
                CASE
                    WHEN i % 5 = 0 THEN 'cancelled'
                    WHEN i % 4 = 0 THEN 'pending'
                    ELSE 'completed'
                END AS status,
                CAST(ROUND(((i * 37) % 10000) / 100.0 + 5.0, 2) AS DECIMAL(10, 2)) AS amount
            FROM range(1, 50001) AS t(i);
            """
        )

        # 500-row restricted table (exercises schema allowlist blocking)
        conn.execute(
            """
            CREATE TABLE secret.payroll AS
            SELECT
                CAST(i AS INTEGER) AS employee_id,
                'emp_' || CAST(i AS VARCHAR) AS employee_name,
                CAST(65000 + (i * 125) % 150000 AS DECIMAL(12, 2)) AS base_salary
            FROM range(1, 501) AS t(i);
            """
        )

        if parquet_path is not None:
            parquet_path.parent.mkdir(parents=True, exist_ok=True)
            if parquet_path.exists():
                parquet_path.unlink()
            escaped_parquet = str(parquet_path).replace("'", "''")
            conn.execute(
                f"COPY (SELECT * FROM analytics.orders LIMIT 5000) "
                f"TO '{escaped_parquet}' (FORMAT PARQUET);"
            )
    finally:
        conn.close()


def main() -> None:
    seed_database(DEFAULT_DB_PATH, DEFAULT_PARQUET_PATH)
    print(f"Seeded DuckDB database at: {DEFAULT_DB_PATH}")
    print(f"Exported sample Parquet at: {DEFAULT_PARQUET_PATH}")


if __name__ == "__main__":
    main()
