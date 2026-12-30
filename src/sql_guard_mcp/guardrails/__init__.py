"""SQL AST guardrail package."""

from sql_guard_mcp.guardrails.ast_guard import ASTGuard
from sql_guard_mcp.guardrails.exceptions import (
    ExplainGateViolation,
    FunctionAccessViolation,
    GuardrailViolation,
    MultiStatementViolation,
    ReadOnlyViolation,
    SyntaxViolation,
    TableAccessViolation,
)
from sql_guard_mcp.guardrails.explain_gate import evaluate_explain_gate
from sql_guard_mcp.guardrails.rules import (
    RESTRICTED_FILE_FUNCTIONS,
    GuardrailResult,
    is_table_reference_allowed,
)

__all__ = [
    "RESTRICTED_FILE_FUNCTIONS",
    "ASTGuard",
    "ExplainGateViolation",
    "FunctionAccessViolation",
    "GuardrailResult",
    "GuardrailViolation",
    "MultiStatementViolation",
    "ReadOnlyViolation",
    "SyntaxViolation",
    "TableAccessViolation",
    "evaluate_explain_gate",
    "is_table_reference_allowed",
]
