"""Strict Pydantic v2 configuration models and YAML loader."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _split_yaml_comment(line: str) -> tuple[str, str]:
    """Split a YAML line into (code_part, comment_part), respecting quotes."""
    in_single = False
    in_double = False
    escaped = False

    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i], line[i:]

    return line, ""


def _interpolate_env_vars(raw_text: str) -> str:
    """Expand ``${ENV_VAR}`` placeholders in non-comment YAML text."""

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name not in os.environ:
            raise ValueError(
                f"Missing required environment variable '{var_name}' referenced in configuration."
            )
        return os.environ[var_name]

    interpolated_lines: list[str] = []
    for line in raw_text.splitlines(keepends=True):
        code_part, comment_part = _split_yaml_comment(line)
        interpolated_lines.append(_ENV_VAR_PATTERN.sub(_replace, code_part) + comment_part)
    return "".join(interpolated_lines)


class ServerConfig(BaseModel):
    """MCP server metadata and logging configuration."""

    model_config = ConfigDict(extra="forbid")

    name: str = "sql-guard-mcp"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized in _VALID_LOG_LEVELS:
                return normalized
        return value


class ExplainGateConfig(BaseModel):
    """Pre-flight EXPLAIN cost and scan gate policy."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "warn", "block"] = "block"
    max_estimated_rows: int = Field(default=1_000_000, ge=0)
    block_full_table_scan: bool = True
    small_table_row_threshold: int = Field(default=10_000, ge=0)


class DefaultsConfig(BaseModel):
    """Global guardrail defaults inherited by every engine."""

    model_config = ConfigDict(extra="forbid")

    default_limit: int = Field(default=100, gt=0)
    hard_max_limit: int = Field(default=1000, gt=0)
    query_timeout_seconds: int = Field(default=30, gt=0)
    explain_gate: ExplainGateConfig = Field(default_factory=ExplainGateConfig)

    @model_validator(mode="after")
    def _check_limit_bounds(self) -> DefaultsConfig:
        if self.default_limit > self.hard_max_limit:
            raise ValueError(
                f"default_limit ({self.default_limit}) cannot exceed "
                f"hard_max_limit ({self.hard_max_limit})."
            )
        return self


class ResolvedPolicy(BaseModel):
    """Effective guardrail policy for a specific engine after inheriting defaults."""

    model_config = ConfigDict(extra="forbid")

    default_limit: int = Field(gt=0)
    hard_max_limit: int = Field(gt=0)
    query_timeout_seconds: int = Field(gt=0)
    explain_gate: ExplainGateConfig

    @model_validator(mode="after")
    def _check_limit_bounds(self) -> ResolvedPolicy:
        if self.default_limit > self.hard_max_limit:
            raise ValueError(
                f"Resolved default_limit ({self.default_limit}) cannot exceed "
                f"hard_max_limit ({self.hard_max_limit})."
            )
        return self


class EngineConfig(BaseModel):
    """Per-engine connection and guardrail configuration."""

    model_config = ConfigDict(extra="allow")

    type: str
    dialect: str
    database: str | None = None
    read_only: bool = True
    extensions: list[str] = Field(default_factory=list)
    allow_file_functions: bool = False
    default_schema: str = "main"
    allowed_schemas: list[str] = Field(default_factory=list)
    allowed_tables: list[str] = Field(default_factory=list)

    default_limit: int | None = Field(default=None, gt=0)
    hard_max_limit: int | None = Field(default=None, gt=0)
    query_timeout_seconds: int | None = Field(default=None, gt=0)
    explain_gate: ExplainGateConfig | None = None

    @field_validator("dialect")
    @classmethod
    def _validate_dialect(cls, value: str) -> str:
        normalized = value.strip().lower()
        try:
            sqlglot.Dialect.get_or_raise(normalized)
        except ValueError as exc:
            raise ValueError(f"Invalid sqlglot dialect '{value}': {exc}") from exc
        return normalized

    def resolve_policy(self, defaults: DefaultsConfig) -> ResolvedPolicy:
        """Resolve effective policy by falling back to ``defaults`` for unset fields."""
        if self.explain_gate is None:
            explain_gate = defaults.explain_gate.model_copy(deep=True)
        else:
            overrides = {
                field_name: getattr(self.explain_gate, field_name)
                for field_name in self.explain_gate.model_fields_set
            }
            explain_gate = defaults.explain_gate.model_copy(update=overrides, deep=True)

        return ResolvedPolicy(
            default_limit=(
                self.default_limit if self.default_limit is not None else defaults.default_limit
            ),
            hard_max_limit=(
                self.hard_max_limit if self.hard_max_limit is not None else defaults.hard_max_limit
            ),
            query_timeout_seconds=(
                self.query_timeout_seconds
                if self.query_timeout_seconds is not None
                else defaults.query_timeout_seconds
            ),
            explain_gate=explain_gate,
        )


class AppConfig(BaseModel):
    """Top-level application configuration."""

    model_config = ConfigDict(extra="forbid")

    server: ServerConfig = Field(default_factory=ServerConfig)
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    engines: dict[str, EngineConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_engine_policies(self) -> AppConfig:
        for name, engine in self.engines.items():
            try:
                engine.resolve_policy(self.defaults)
            except ValueError as exc:
                raise ValueError(f"Invalid policy for engine '{name}': {exc}") from exc
        return self


def load_config(path: str | Path) -> AppConfig:
    """Load YAML config, interpolate ``${ENV_VAR}`` placeholders, and validate."""
    config_path = Path(path)
    raw_text = config_path.read_text(encoding="utf-8")
    interpolated = _interpolate_env_vars(raw_text)
    data = yaml.safe_load(interpolated)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise TypeError(
            f"Configuration file '{config_path}' must contain a YAML mapping at the root."
        )
    return AppConfig.model_validate(data)
