"""End-to-end Stdio JSON-RPC test spawning the real orchestrator-mcp process."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_mcp_stdio_server_tools_and_plan_snapshot(isolated_home: Path, temp_repo: Path) -> None:
    async def _run() -> None:
        env = dict(os.environ)
        env["ORCHESTRATOR_HOME"] = str(isolated_home)
        project_src = str(Path(__file__).resolve().parent.parent / "src")
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{project_src}{os.pathsep}{existing_pp}" if existing_pp else project_src

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_orchestrator.mcp_server"],
            env=env,
        )

        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                tool_names = sorted(t.name for t in tools_res.tools)
                assert tool_names == [
                    "app_ack_notification",
                    "app_dispatch_ready",
                    "app_get_board_state",
                    "app_get_task_debug",
                    "app_list_runs",
                    "app_task_action",
                    "app_update_settings",
                    "orchestrator_cancel_or_cleanup",
                    "orchestrator_dispatch_ready",
                    "orchestrator_dispatch_task",
                    "orchestrator_get_delivery_report",
                    "orchestrator_get_snapshot",
                    "orchestrator_get_task_review",
                    "orchestrator_integrate_task",
                    "orchestrator_open_board",
                    "orchestrator_preflight",
                    "orchestrator_run_review",
                    "orchestrator_submit_plan",
                    "orchestrator_submit_review",
                    "orchestrator_wait_any",
                    "orchestrator_wait_task",
                ]

                pf_res = await session.call_tool("orchestrator_preflight", {"adapter_name": "mock"})
                pf_payload = json.loads(pf_res.content[0].text)
                assert pf_payload["ok"] is True

                plan_res = await session.call_tool(
                    "orchestrator_submit_plan",
                    {
                        "repo_path": str(temp_repo),
                        "goal": "MCP stdio smoke",
                        "tasks": [
                            {
                                "id": "t1",
                                "title": "Mock task",
                                "description": "Edit src/app.py",
                                "scope": ["src/"],
                                "depends_on": [],
                                "adapter": "mock",
                            }
                        ],
                    },
                )
                plan_payload = json.loads(plan_res.content[0].text)
                run_id = plan_payload["run_id"]

                snap_res = await session.call_tool(
                    "orchestrator_get_snapshot",
                    {"repo_path": str(temp_repo), "run_id": run_id},
                )
                snap_payload = json.loads(snap_res.content[0].text)
                assert snap_payload["tasks"][0]["status"] == "READY"

                disp_res = await session.call_tool(
                    "orchestrator_dispatch_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1"},
                )
                disp_payload = json.loads(disp_res.content[0].text)
                assert disp_payload["dispatched"] is True

                wait_res = await session.call_tool(
                    "orchestrator_wait_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1", "timeout_sec": 15},
                )
                wait_payload = json.loads(wait_res.content[0].text)
                assert wait_payload["status"] == "REVIEW"

                rev_res = await session.call_tool(
                    "orchestrator_get_task_review",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1"},
                )
                rev_payload = json.loads(rev_res.content[0].text)
                assert rev_payload["contract_status"] == "VALID"

                app_res = await session.call_tool(
                    "orchestrator_submit_review",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "decision": "approve",
                        "feedback": "looks good",
                    },
                )
                app_payload = json.loads(app_res.content[0].text)
                assert app_payload["status"] == "APPROVED"

                cl_res = await session.call_tool(
                    "orchestrator_cancel_or_cleanup",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "cleanup",
                        "delete_branch": True,
                    },
                )
                cl_payload = json.loads(cl_res.content[0].text)
                assert cl_payload["action"] == "cleanup"

    asyncio.run(_run())
