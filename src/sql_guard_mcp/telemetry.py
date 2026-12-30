"""Structured JSON-lines audit telemetry written strictly to stderr."""

from __future__ import annotations

import hashlib
import logging
import sys
from datetime import UTC, datetime
from typing import Literal, TextIO

from pydantic import BaseModel, Field

AuditEventType = Literal[
    "query_executed",
    "query_blocked",
    "query_error",
    "explain_executed",
    "metadata_blocked",
]

AuditVerdict = Literal["allowed", "blocked", "error"]


def hash_sql(sql: str) -> str:
    """Return the SHA-256 hex digest of a SQL string."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class AuditEvent(BaseModel):
    """Structured audit log entry for every query or blocked metadata attempt."""

    timestamp: str = Field(default_factory=_utc_now_iso)
    event: AuditEventType
    engine: str
    dialect: str | None = None
    query_hash: str | None = None
    original_sql: str | None = None
    rewritten_sql: str | None = None
    verdict: AuditVerdict
    rule: str | None = None
    warnings: list[str] = Field(default_factory=list)
    row_count: int | None = None
    execution_ms: float | None = None


class _StderrStreamHandler(logging.StreamHandler[TextIO]):
    """StreamHandler that always targets the current ``sys.stderr``."""

    def __init__(self) -> None:
        super().__init__()

    @property
    def stream(self) -> TextIO:  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, _value: TextIO | None) -> None:
        # Ignore base class stream assignment so sys.stderr redirection works cleanly.
        pass


class AuditLogger:
    """Emits single-line JSON ``AuditEvent`` records to stderr (never stdout)."""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        stream: TextIO | None = None,
        sink: list[AuditEvent] | None = None,
        logger_name: str = "sql_guard_mcp.audit",
    ) -> None:
        self._sink = sink
        if logger is not None:
            self._logger = logger
        else:
            audit_logger = logging.getLogger(logger_name)
            audit_logger.setLevel(logging.INFO)
            audit_logger.propagate = False
            # Replace existing handlers only when an explicit stream is requested,
            # or install the dynamic stderr handler if none exist yet.
            if stream is not None:
                audit_logger.handlers.clear()
                handler: logging.Handler = logging.StreamHandler(stream)
            elif not audit_logger.handlers:
                handler = _StderrStreamHandler()
            else:
                handler = audit_logger.handlers[0]
            handler.setFormatter(logging.Formatter("%(message)s"))
            if handler not in audit_logger.handlers:
                audit_logger.addHandler(handler)
            self._logger = audit_logger

    def log(self, event: AuditEvent) -> AuditEvent:
        """Record ``event`` in the optional in-memory sink and write JSON line to stderr."""
        if self._sink is not None:
            self._sink.append(event)
        self._logger.info(event.model_dump_json())
        return event
