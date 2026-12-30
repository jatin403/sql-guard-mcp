"""Structured guardrail exceptions serialized cleanly for MCP clients."""

from __future__ import annotations


class GuardrailViolation(Exception):
    """Base exception raised when a SQL query violates a guardrail rule."""

    def __init__(self, rule: str, message: str, suggestion: str | None = None) -> None:
        self.rule = rule
        self.message = message
        self.suggestion = suggestion
        super().__init__(message)

    def to_dict(self) -> dict[str, str | None]:
        """Serialize the violation into an MCP-friendly JSON payload."""
        return {
            "error": "guardrail_violation",
            "rule": self.rule,
            "message": self.message,
            "suggestion": self.suggestion,
        }


class SyntaxViolation(GuardrailViolation):
    """Raised when SQL is empty, comment-only, or fails strict parsing."""

    RULE = "invalid_sql"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)


class MultiStatementViolation(GuardrailViolation):
    """Raised when a query contains more than one SQL statement."""

    RULE = "single_statement_only"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)


class ReadOnlyViolation(GuardrailViolation):
    """Raised when a query attempts DDL, DML, or other non-read-only operations."""

    RULE = "read_only_only"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)


class TableAccessViolation(GuardrailViolation):
    """Raised when a query references a schema or table outside the allowlist."""

    RULE = "table_allowlist"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)


class FunctionAccessViolation(GuardrailViolation):
    """Raised when a query invokes a restricted file or system function."""

    RULE = "restricted_function"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)


class ExplainGateViolation(GuardrailViolation):
    """Raised when a query plan exceeds pre-flight EXPLAIN cost or scan limits."""

    RULE = "explain_gate"

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(rule=self.RULE, message=message, suggestion=suggestion)
