"""Engine-agnostic pre-flight EXPLAIN cost and scan gate evaluator."""

from __future__ import annotations

from sql_guard_mcp.config import ExplainGateConfig
from sql_guard_mcp.engines.base import PlanAnalysis
from sql_guard_mcp.guardrails.exceptions import ExplainGateViolation

_DEFAULT_SUGGESTION = (
    "Add selective WHERE filters, partition predicates, or tighter time ranges "
    "to reduce scanned rows before retrying."
)


def evaluate_explain_gate(plan: PlanAnalysis, config: ExplainGateConfig) -> list[str]:
    """Evaluate a normalized query plan against the configured EXPLAIN gate policy.

    Returns warning strings when ``config.mode == "warn"`` (or empty list when
    ``config.mode == "off"`` or no rules trigger). Raises ``ExplainGateViolation``
    when ``config.mode == "block"`` and one or more findings trigger.
    """
    if config.mode == "off":
        return []

    findings: list[str] = []

    if plan.estimated_rows is not None and plan.estimated_rows > config.max_estimated_rows:
        findings.append(
            f"Estimated row count ({plan.estimated_rows:,}) exceeds "
            f"max_estimated_rows ({config.max_estimated_rows:,})."
        )

    if config.block_full_table_scan:
        if plan.scans:
            for scan in plan.scans:
                is_small_exempt = (
                    scan.estimated_rows is not None
                    and scan.estimated_rows < config.small_table_row_threshold
                )
                if not scan.has_filter and not is_small_exempt:
                    est_desc = (
                        f"~{scan.estimated_rows:,} estimated rows"
                        if scan.estimated_rows is not None
                        else "unknown estimated rows"
                    )
                    findings.append(
                        f"Unfiltered {scan.scan_type} on '{scan.table}' ({est_desc})."
                    )
        elif plan.has_full_table_scan and (
            plan.estimated_rows is None or plan.estimated_rows >= config.small_table_row_threshold
        ):
            est_desc = (
                f"~{plan.estimated_rows:,} estimated rows"
                if plan.estimated_rows is not None
                else "unknown estimated rows"
            )
            findings.append(f"Unfiltered full-table scan detected ({est_desc}).")

    if not findings:
        return []

    if config.mode == "warn":
        return findings

    raise ExplainGateViolation(
        message="Query blocked by EXPLAIN gate: " + " ".join(findings),
        suggestion=_DEFAULT_SUGGESTION,
    )
