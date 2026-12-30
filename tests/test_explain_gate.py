"""Unit tests for the engine-agnostic EXPLAIN gate evaluator."""

from __future__ import annotations

import pytest

from sql_guard_mcp.config import ExplainGateConfig
from sql_guard_mcp.engines.base import PlanAnalysis, TableScanInfo
from sql_guard_mcp.guardrails.exceptions import ExplainGateViolation
from sql_guard_mcp.guardrails.explain_gate import evaluate_explain_gate


def test_mode_off_passes_huge_unfiltered_scan() -> None:
    plan = PlanAnalysis(
        estimated_rows=10_000_000,
        has_full_table_scan=True,
        scans=[
            TableScanInfo(
                table="analytics.events",
                scan_type="SEQ_SCAN",
                has_filter=False,
                estimated_rows=10_000_000,
            )
        ],
        scanned_tables=["analytics.events"],
    )
    cfg = ExplainGateConfig(mode="off", max_estimated_rows=100, block_full_table_scan=True)
    assert evaluate_explain_gate(plan, cfg) == []


def test_mode_warn_returns_warning_strings_without_raising() -> None:
    plan = PlanAnalysis(
        estimated_rows=2_000_000,
        has_full_table_scan=True,
        scans=[
            TableScanInfo(
                table="analytics.orders",
                scan_type="SEQ_SCAN",
                has_filter=False,
                estimated_rows=2_000_000,
            )
        ],
        scanned_tables=["analytics.orders"],
    )
    cfg = ExplainGateConfig(
        mode="warn",
        max_estimated_rows=1_000_000,
        block_full_table_scan=True,
        small_table_row_threshold=10_000,
    )
    warnings = evaluate_explain_gate(plan, cfg)
    assert len(warnings) == 2
    assert any("2,000,000" in w for w in warnings)
    assert any("analytics.orders" in w for w in warnings)


def test_mode_block_raises_on_estimated_rows_exceeding_max() -> None:
    plan = PlanAnalysis(
        estimated_rows=2_500_000,
        has_full_table_scan=False,
        scans=[
            TableScanInfo(
                table="analytics.orders",
                scan_type="SEQ_SCAN",
                has_filter=True,
                estimated_rows=2_500_000,
            )
        ],
        scanned_tables=["analytics.orders"],
    )
    cfg = ExplainGateConfig(mode="block", max_estimated_rows=1_000_000, block_full_table_scan=True)
    with pytest.raises(ExplainGateViolation) as exc_info:
        evaluate_explain_gate(plan, cfg)
    assert exc_info.value.rule == "explain_gate"
    assert "2,500,000" in exc_info.value.message
    assert exc_info.value.suggestion is not None


def test_mode_block_raises_on_unfiltered_large_scan() -> None:
    plan = PlanAnalysis(
        estimated_rows=50_000,
        has_full_table_scan=True,
        scans=[
            TableScanInfo(
                table="analytics.orders",
                scan_type="SEQ_SCAN",
                has_filter=False,
                estimated_rows=50_000,
            )
        ],
        scanned_tables=["analytics.orders"],
    )
    cfg = ExplainGateConfig(
        mode="block",
        max_estimated_rows=1_000_000,
        block_full_table_scan=True,
        small_table_row_threshold=10_000,
    )
    with pytest.raises(ExplainGateViolation) as exc_info:
        evaluate_explain_gate(plan, cfg)
    assert "analytics.orders" in exc_info.value.message
    assert "SEQ_SCAN" in exc_info.value.message


def test_small_table_unfiltered_scan_is_exempt() -> None:
    plan = PlanAnalysis(
        estimated_rows=50,
        has_full_table_scan=True,
        scans=[
            TableScanInfo(
                table="main.dim_regions",
                scan_type="SEQ_SCAN",
                has_filter=False,
                estimated_rows=50,
            )
        ],
        scanned_tables=["main.dim_regions"],
    )
    cfg = ExplainGateConfig(
        mode="block",
        max_estimated_rows=1_000_000,
        block_full_table_scan=True,
        small_table_row_threshold=10_000,
    )
    assert evaluate_explain_gate(plan, cfg) == []


def test_join_filtered_large_fact_with_unfiltered_small_dim_passes() -> None:
    plan = PlanAnalysis(
        estimated_rows=50_000,
        has_full_table_scan=True,
        scans=[
            TableScanInfo(
                table="analytics.orders",
                scan_type="SEQ_SCAN",
                has_filter=True,
                estimated_rows=50_000,
            ),
            TableScanInfo(
                table="main.dim_regions",
                scan_type="SEQ_SCAN",
                has_filter=False,
                estimated_rows=50,
            ),
        ],
        scanned_tables=["analytics.orders", "main.dim_regions"],
    )
    cfg = ExplainGateConfig(
        mode="block",
        max_estimated_rows=1_000_000,
        block_full_table_scan=True,
        small_table_row_threshold=10_000,
    )
    assert evaluate_explain_gate(plan, cfg) == []


def test_fallback_when_scans_list_empty() -> None:
    plan = PlanAnalysis(estimated_rows=50_000, has_full_table_scan=True, scans=[])
    cfg = ExplainGateConfig(
        mode="block",
        max_estimated_rows=1_000_000,
        block_full_table_scan=True,
        small_table_row_threshold=10_000,
    )
    with pytest.raises(ExplainGateViolation):
        evaluate_explain_gate(plan, cfg)

    small_plan = PlanAnalysis(estimated_rows=100, has_full_table_scan=True, scans=[])
    assert evaluate_explain_gate(small_plan, cfg) == []
