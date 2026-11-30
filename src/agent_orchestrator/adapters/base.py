"""Abstract base class for pluggable coding-agent adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import AdapterCapabilities, PreflightResult, RawExecutionOutput, TaskExecutionContext


class AgentAdapter(ABC):
    """Unified interface decoupling orchestration logic from specific CLI/RPC agents."""

    name: str
    capabilities: AdapterCapabilities

    @abstractmethod
    def preflight(self, force: bool = False) -> PreflightResult:
        """Verify binary availability, version, and required CLI capability tokens."""

    @abstractmethod
    def run(self, ctx: TaskExecutionContext) -> RawExecutionOutput:
        """Execute a single task inside ctx.worktree_path and return raw process output."""
