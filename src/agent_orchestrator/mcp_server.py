"""FastMCP Stdio Server exposing Local Agent Orchestrator tools to Antigravity."""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from .orchestrator import Orchestrator


# Never emit logs to stdout on a Stdio MCP server (stdout carries JSON-RPC frames).
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agent_orchestrator.mcp")

mcp = MCPServer("agent-orchestrator")
_orchestrator: Orchestrator | None = None


def _get_orch() -> Orchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = Orchestrator()
    return _orchestrator


@mcp.tool()
def orchestrator_preflight(adapter_name: str = "codex", force: bool = False) -> dict[str, Any]:
    """Check whether an agent adapter binary, version, and required CLI flags are working."""
    return _get_orch().preflight(adapter_name=adapter_name, force=force)


@mcp.tool()
def orchestrator_submit_plan(
    repo_path: str,
    goal: str,
    tasks: list[dict[str, Any]],
    base_branch: str | None = None,
) -> dict[str, Any]:
    """Validate a DAG task plan with scopes and persist a new orchestration run in SQLite."""
    return _get_orch().submit_plan(
        repo_path=repo_path,
        goal=goal,
        tasks=tasks,
        base_branch=base_branch,
    )


@mcp.tool()
def orchestrator_get_snapshot(repo_path: str, run_id: str | None = None) -> dict[str, Any]:
    """Recover stale worker leases and return a compact project status snapshot."""
    return _get_orch().get_snapshot(repo_path=repo_path, run_id=run_id)


@mcp.tool()
def orchestrator_dispatch_task(
    repo_path: str,
    run_id: str,
    task_id: str | None = None,
    adapter_name: str | None = None,
) -> dict[str, Any]:
    """Create an isolated Git worktree and launch a background worker for a READY task."""
    return _get_orch().dispatch_task(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        adapter_name=adapter_name,
        async_mode=True,
    )


@mcp.tool()
def orchestrator_wait_task(
    repo_path: str,
    run_id: str,
    task_id: str,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Short-poll wait (up to 60s) for a running background worker task to transition state."""
    return _get_orch().wait_task(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        timeout_sec=timeout_sec,
    )


@mcp.tool()
def orchestrator_get_task_review(repo_path: str, run_id: str, task_id: str) -> dict[str, Any]:
    """Inspect diff, Layer-1 Git facts, scope violations, contract report, and log tail."""
    return _get_orch().get_task_review(repo_path=repo_path, run_id=run_id, task_id=task_id)


@mcp.tool()
def orchestrator_submit_review(
    repo_path: str,
    run_id: str,
    task_id: str,
    decision: str,
    feedback: str = "",
) -> dict[str, Any]:
    """Approve a reviewed task or request changes (re-queuing rework up to max_retries)."""
    return _get_orch().submit_review(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        decision=decision,
        feedback=feedback,
    )


@mcp.tool()
def orchestrator_cancel_or_cleanup(
    repo_path: str,
    run_id: str,
    task_id: str,
    action: str,
    delete_branch: bool = False,
) -> dict[str, Any]:
    """Cancel a RUNNING task (killing its process tree) or cleanup a finished task worktree."""
    return _get_orch().cancel_or_cleanup(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        action=action,
        delete_branch=delete_branch,
    )


def main() -> None:
    """Entrypoint for the Stdio MCP server."""
    logger.info("Starting agent-orchestrator MCP stdio server")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
