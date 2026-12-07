"""MCP Stdio Server exposing Local Agent Orchestrator tools and native MCP App UI."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from .orchestrator import Orchestrator


# Never emit logs to stdout on a Stdio MCP server (stdout carries JSON-RPC frames).
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agent_orchestrator.mcp")

BOARD_URI = "ui://orchestrator/board.html"
BOARD_INLINE_META: dict[str, Any] = {"ui": {"resourceUri": BOARD_URI}}
BOARD_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": BOARD_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Orchestrator"},
            {"type": "global", "title": "Orchestrator"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}

mcp = MCPServer("agent-orchestrator")
_orchestrator: Orchestrator | None = None


def _get_orch() -> Orchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = Orchestrator()
    return _orchestrator


@mcp.resource(
    BOARD_URI,
    name="Orchestrator Board",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def orchestrator_board_html() -> str:
    """Serve the bundled single-file MCP App UI."""
    override = os.environ.get("ORCHESTRATOR_UI_HTML", "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return override_path.read_text(encoding="utf-8")
    dist_path = Path(__file__).resolve().parent / "ui_dist" / "board.html"
    if not dist_path.is_file():
        raise FileNotFoundError(f"MCP App UI bundle missing at {dist_path}; run `npm run build` in ui/")
    return dist_path.read_text(encoding="utf-8")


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
    auto_review: bool | None = None,
    auto_rework: bool | None = None,
    auto_integrate: bool | None = None,
) -> dict[str, Any]:
    """Validate a DAG task plan with scopes and persist a new orchestration run in SQLite."""
    return _get_orch().submit_plan(
        repo_path=repo_path,
        goal=goal,
        tasks=tasks,
        base_branch=base_branch,
        auto_review=auto_review,
        auto_rework=auto_rework,
        auto_integrate=auto_integrate,
    )


@mcp.tool(
    name="orchestrator_open_board",
    title="Orchestrator",
    meta=BOARD_PANE_META,
)
def orchestrator_open_board(
    repo_path: str | None = None,
    run_id: str | None = None,
) -> CallToolResult:
    """Open or refresh the interactive Orchestrator dashboard in the side pane or sidebar."""
    board_state = _get_orch().get_board_state(repo_path=repo_path, run_id=run_id)
    summary = {
        "selected_repo": board_state.get("selected_repo"),
        "selected_run_id": board_state.get("selected_run_id"),
        "run_count": len(board_state.get("runs") or []),
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))],
        structuredContent=board_state,
    )


@mcp.tool(meta=BOARD_INLINE_META)
def orchestrator_get_snapshot(repo_path: str, run_id: str | None = None) -> CallToolResult:
    """Recover stale worker leases and return a compact project status snapshot."""
    snapshot = _get_orch().get_snapshot(repo_path=repo_path, run_id=run_id)
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(snapshot, ensure_ascii=False))],
        structuredContent=snapshot,
    )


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
def orchestrator_dispatch_ready(
    repo_path: str,
    run_id: str,
    max_to_dispatch: int | None = None,
    adapter_name: str | None = None,
) -> dict[str, Any]:
    """Dispatch all non-conflicting READY tasks in parallel up to max_concurrency."""
    return _get_orch().dispatch_ready(
        repo_path=repo_path,
        run_id=run_id,
        max_to_dispatch=max_to_dispatch,
        adapter_name=adapter_name,
        async_mode=True,
    )


@mcp.tool()
def orchestrator_wait_any(
    repo_path: str,
    run_id: str,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Wait up to 60s until any active worker or reviewer job in run_id finishes."""
    return _get_orch().wait_any(
        repo_path=repo_path,
        run_id=run_id,
        timeout_sec=timeout_sec,
    )


@mcp.tool()
def orchestrator_run_review(
    repo_path: str,
    run_id: str,
    task_id: str,
    reviewer_adapter: str | None = None,
    reviewer_model: str | None = None,
    auto_apply: bool = True,
    auto_rework: bool | None = None,
) -> dict[str, Any]:
    """Launch an independent Reviewer Agent against a task in REVIEW status."""
    return _get_orch().run_review(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        reviewer_adapter=reviewer_adapter,
        reviewer_model=reviewer_model,
        auto_apply=auto_apply,
        auto_rework=auto_rework,
        async_mode=True,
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


@mcp.tool()
def orchestrator_integrate_task(
    repo_path: str,
    run_id: str,
    task_id: str,
    test_commands: list[list[str] | str] | None = None,
    auto_rework: bool | None = None,
) -> dict[str, Any]:
    """Merge an APPROVED task branch into the run's integration branch and run integration tests."""
    return _get_orch().integrate_task(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        test_commands=test_commands,
        auto_rework=auto_rework,
        async_mode=True,
    )


@mcp.tool()
def orchestrator_get_delivery_report(repo_path: str, run_id: str) -> dict[str, Any]:
    """Get final integration branch diff summary, merge readiness, and merge command."""
    return _get_orch().get_delivery_report(repo_path=repo_path, run_id=run_id)


@mcp.tool(meta=APP_ONLY_META)
def app_list_runs(limit: int = 30) -> dict[str, Any]:
    """App-only: list orchestration runs across all tracked repositories."""
    return {"runs": _get_orch().list_all_runs(limit=limit)}


@mcp.tool(meta=APP_ONLY_META)
def app_get_board_state(
    repo_path: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """App-only: fetch full board state (runs + active run snapshot) for the UI."""
    return _get_orch().get_board_state(repo_path=repo_path, run_id=run_id)


@mcp.tool(meta=APP_ONLY_META)
def app_get_task_debug(
    repo_path: str,
    run_id: str,
    task_id: str,
    attempt_no: int | None = None,
) -> dict[str, Any]:
    """App-only: fetch full task debug bundle (prompt, command, timeline, logs, diff, reviews)."""
    return _get_orch().get_task_debug(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        attempt_no=attempt_no,
    )


@mcp.tool(meta=APP_ONLY_META)
def app_task_action(
    repo_path: str,
    run_id: str,
    task_id: str,
    action: str,
    feedback: str = "",
    adapter_name: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    delete_branch: bool = False,
) -> dict[str, Any]:
    """App-only: perform dispatch/retry/cancel/approve/request_changes/cleanup/run_review/integrate from the board."""
    return _get_orch().task_action(
        repo_path=repo_path,
        run_id=run_id,
        task_id=task_id,
        action=action,
        feedback=feedback,
        adapter_name=adapter_name,
        model=model,
        reasoning_effort=reasoning_effort,
        delete_branch=delete_branch,
    )


@mcp.tool(meta=APP_ONLY_META)
def app_update_settings(
    default_adapter: str | None = None,
    default_model: str | None = None,
    default_reasoning_effort: str | None = None,
    max_concurrency: int | None = None,
    auto_review: bool | None = None,
    auto_rework: bool | None = None,
    repo_path: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """App-only: update global agent/model/reasoning_effort/concurrency settings and return board_state."""
    orch = _get_orch()
    settings = orch.update_runtime_settings(
        default_adapter=default_adapter,
        default_model=default_model,
        default_reasoning_effort=default_reasoning_effort,
        max_concurrency=max_concurrency,
        auto_review=auto_review,
        auto_rework=auto_rework,
    )
    return {
        "ok": True,
        "settings": settings,
        "board_state": orch.get_board_state(repo_path=repo_path, run_id=run_id),
    }


@mcp.tool(meta=APP_ONLY_META)
def app_dispatch_ready(repo_path: str, run_id: str) -> dict[str, Any]:
    """App-only: dispatch all non-conflicting READY tasks in parallel and return updated board_state."""
    res = _get_orch().dispatch_ready(repo_path=repo_path, run_id=run_id, async_mode=True)
    return {
        "ok": True,
        "dispatch_result": res,
        "board_state": _get_orch().get_board_state(repo_path=repo_path, run_id=run_id),
    }


@mcp.tool(meta=APP_ONLY_META)
def app_ack_notification(repo_path: str, notification_id: int) -> dict[str, Any]:
    """App-only: acknowledge a NEEDS_HUMAN alert and return refreshed board_state."""
    ack_res = _get_orch().ack_notification(repo_path=repo_path, notification_id=notification_id)
    return {
        "ok": ack_res["ok"],
        "ack_result": ack_res,
        "board_state": _get_orch().get_board_state(repo_path=repo_path),
    }


def main() -> None:
    """Entrypoint for the Stdio MCP server."""
    logger.info("Starting agent-orchestrator MCP stdio server")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
