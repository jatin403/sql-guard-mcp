"""Factory registry mapping engine types to EngineAdapter implementations."""

from __future__ import annotations

from sql_guard_mcp.config import AppConfig, EngineConfig
from sql_guard_mcp.engines.base import EngineAdapter
from sql_guard_mcp.engines.duckdb import DuckDBAdapter


class AdapterRegistry:
    """Registry for creating EngineAdapter instances from YAML engine configs."""

    def __init__(self) -> None:
        self._factories: dict[str, type[EngineAdapter]] = {"duckdb": DuckDBAdapter}

    def register(self, engine_type: str, adapter_cls: type[EngineAdapter]) -> None:
        """Register an adapter class for the given ``engine_type``."""
        normalized = engine_type.strip().lower()
        if not normalized:
            raise ValueError("engine_type must be a non-empty string.")
        self._factories[normalized] = adapter_cls

    def create(self, name: str, config: EngineConfig) -> EngineAdapter:
        """Instantiate an adapter matching ``config.type``."""
        engine_type = config.type.strip().lower()
        adapter_cls = self._factories.get(engine_type)
        if adapter_cls is None:
            supported = ", ".join(sorted(self._factories))
            raise ValueError(
                f"Unsupported engine type '{config.type}' for engine '{name}'. "
                f"Supported types: [{supported}]."
            )
        return adapter_cls(name, config)

    def create_all(self, app_config: AppConfig) -> dict[str, EngineAdapter]:
        """Instantiate adapters for every engine defined in ``app_config``."""
        return {
            name: self.create(name, engine_config)
            for name, engine_config in app_config.engines.items()
        }
