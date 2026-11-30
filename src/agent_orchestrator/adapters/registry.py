"""Registry resolving adapter names to configured AgentAdapter instances."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..config import load_adapter_config
from .base import AgentAdapter
from .codex import CodexAdapter
from .mock import MockAdapter


AdapterFactory = Callable[[Path, dict[str, Any]], AgentAdapter]


class AdapterRegistry:
    """Extensible registry for coding-agent adapters."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self._factories: dict[str, AdapterFactory] = {
            "codex": lambda h, cfg: CodexAdapter(h, cfg),
            "mock": lambda h, cfg: MockAdapter(h, cfg),
        }
        self._overrides: dict[str, dict[str, Any]] = {}

    def register(self, name: str, factory: AdapterFactory) -> None:
        self._factories[name] = factory

    def set_config_override(self, name: str, override: dict[str, Any]) -> None:
        self._overrides[name] = override

    def available_adapters(self) -> list[str]:
        return sorted(self._factories.keys())

    def get(self, name: str) -> AgentAdapter:
        if name not in self._factories:
            raise ValueError(
                f"Unknown adapter '{name}'. Available: {', '.join(self.available_adapters())}"
            )
        cfg = load_adapter_config(self.home, name)
        if name in self._overrides:
            cfg = {**cfg, **self._overrides[name]}
        return self._factories[name](self.home, cfg)
