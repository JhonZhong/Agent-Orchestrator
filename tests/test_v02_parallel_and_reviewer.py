"""Tests for V0.2b parallel scope-safe dispatch, automated reviewer, and NEEDS_HUMAN notifications."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_orchestrator.db import ProjectDB
from agent_orchestrator.models import RunStatus, TaskStatus
from agent_orchestrator.orchestrator import Orchestrator


def test_parallel_dispatch_respects_max_concurrency_and_scope_conflicts(
    isolated_home: Path, temp_repo: Path
) -> None:
    orch = Orchestrator(isolated_home)
    orch.global_config["max_concurrency"] = 2

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Parallel dispatch with scope serialization",
        tasks=[
            {
                "id": "t1",
                "title": "Module A1",
                "description": "Write src/a/one.py",
                "scope": ["src/a/"],
                "depends_on": [],
                "adapter": "mock",
            },
            {
                "id": "t2",
                "title": "Module B1",
                "description": "Write src/b/two.py",
                "scope": ["src/b/"],
                "depends_on": [],
                "adapter": "mock",
            },
            {
                "id": "t3",
                "title": "Module A2 (conflicts with t1)",
                "description": "Write src/a/sub.py",
                "scope": ["src/a/sub.py"],
                "depends_on": [],
                "adapter": "mock",
            },
        ],
    )
    run_id = plan["run_id"]

    orch.set_mock_behavior("t1", {"file": "src/a/one.py", "sleep_sec": 0.4})
    orch.set_mock_behavior("t2", {"file": "src/b/two.py", "sleep_sec": 0.4})
    orch.set_mock_behavior("t3", {"file": "src/a/sub.py"})

    res = orch.dispatch_ready(str(temp_repo), run_id, async_mode=True)
    started_ids = [d["task_id"] for d in res["dispatched_tasks"]]
    assert started_ids == ["t1", "t2"]
    assert res["deferred_due_to_scope_conflict"] == [{"task_id": "t3", "conflicts_with": "t1"}]

    # Wait until both parallel workers finish via wait_any
    for _ in range(10):
        w = orch.wait_any(str(temp_repo), run_id, timeout_sec=10)
        if not w["active_task_ids"]:
            break

    snap = orch.get_snapshot(str(temp_repo), run_id)
    statuses = {t["id"]: t["status"] for t in snap["tasks"]}
    assert statuses["t1"] == TaskStatus.REVIEW.value
    assert statuses["t2"] == TaskStatus.REVIEW.value
    assert statuses["t3"] == TaskStatus.READY.value

    # Now that t1 is no longer RUNNING, t3 dispatches cleanly
    res2 = orch.dispatch_ready(str(temp_repo), run_id, async_mode=True)
    assert [d["task_id"] for d in res2["dispatched_tasks"]] == ["t3"]
    orch.wait_task(str(temp_repo), run_id, "t3", timeout_sec=10)
    assert orch.get_snapshot(str(temp_repo), run_id)["tasks"][2]["status"] == TaskStatus.REVIEW.value


def test_automated_reviewer_approve_and_unlock_downstream(
    isolated_home: Path, temp_repo: Path
) -> None:
    orch = Orchestrator(isolated_home)
    orch.global_config["reviewer_adapter"] = "mock"

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Auto review unlocks downstream",
        auto_review=True,
        auto_rework=False,
        tasks=[
            {
                "id": "impl",
                "title": "Implement core",
                "description": "Edit src/app.py",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
            },
            {
                "id": "docs",
                "title": "Update docs",
                "description": "Edit README.md",
                "scope": ["README.md"],
                "depends_on": ["impl"],
                "adapter": "mock",
            },
        ],
    )
    run_id = plan["run_id"]
    orch.set_mock_behavior("impl", {"file": "src/app.py", "content": "def hello():\n    return 'v2'\n"})
    orch.set_mock_behavior(
        "impl:review",
        {
            "mode": "review_approve",
            "summary": "All checks passed",
            "issues": [{"severity": "nit", "file": "src/app.py", "message": "Optional docstring"}],
            "tests_verified": [{"command": "pytest", "passed": True, "notes": "100% pass"}],
            "feedback": "Looks clean",
        },
    )

    orch.dispatch_task(str(temp_repo), run_id, "impl", async_mode=True)
    wait_res = orch.wait_task(str(temp_repo), run_id, "impl", timeout_sec=15)
    assert wait_res["status"] == TaskStatus.APPROVED.value

    snap = orch.get_snapshot(str(temp_repo), run_id)
    by_id = {t["id"]: t for t in snap["tasks"]}
    assert by_id["docs"]["status"] == TaskStatus.READY.value
    assert by_id["impl"]["latest_review"]["reviewer_adapter"] == "mock"
    assert by_id["impl"]["latest_review"]["issues"][0]["severity"] == "nit"
    assert by_id["impl"]["latest_review"]["tests_verified"][0]["passed"] is True


def test_automated_reviewer_rework_circuit_breaker_and_needs_human_notification(
    isolated_home: Path, temp_repo: Path
) -> None:
    orch = Orchestrator(isolated_home)
    orch.global_config["reviewer_adapter"] = "mock"

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Auto rework hits circuit breaker",
        auto_review=True,
        auto_rework=True,
        tasks=[
            {
                "id": "t1",
                "title": "Fix bug",
                "description": "Edit src/app.py",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 1,
            }
        ],
    )
    run_id = plan["run_id"]
    orch.set_mock_behavior("t1", {"file": "src/app.py", "content": "def hello():\n    return 'broken'\n"})
    orch.set_mock_behavior(
        "t1:review",
        {
            "mode": "review_request_changes",
            "feedback": "Still returning broken string",
            "issues": [{"severity": "blocker", "file": "src/app.py", "message": "Wrong return value"}],
        },
    )

    orch.dispatch_task(str(temp_repo), run_id, "t1", async_mode=True)
    for _ in range(15):
        w = orch.wait_any(str(temp_repo), run_id, timeout_sec=10)
        if not w["active_task_ids"] and not w["active_review_task_ids"]:
            break

    snap = orch.get_snapshot(str(temp_repo), run_id)
    assert snap["run"]["status"] == RunStatus.NEEDS_HUMAN.value
    t1 = snap["tasks"][0]
    assert t1["status"] == TaskStatus.NEEDS_HUMAN.value
    assert t1["retry_count"] == 1
    assert len(snap["notifications"]) == 1
    notif = snap["notifications"][0]
    assert notif["code"] == "REVIEW_MAX_RETRIES"
    assert notif["task_id"] == "t1"

    ack = orch.ack_notification(str(temp_repo), notif["notification_id"])
    assert ack["ok"] is True
    assert orch.get_snapshot(str(temp_repo), run_id)["notifications"] == []


def test_v01_db_migration_adds_runs_reviews_and_notifications(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            repo_path TEXT NOT NULL,
            base_branch TEXT NOT NULL,
            goal TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE tasks (
            task_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            adapter TEXT NOT NULL,
            role TEXT NOT NULL,
            model TEXT,
            status TEXT NOT NULL,
            scope_json TEXT NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 2,
            worktree_path TEXT,
            branch_name TEXT,
            worker_pid INTEGER,
            lease_expires_at REAL,
            last_error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (run_id, task_id)
        );
        CREATE TABLE task_deps (
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            depends_on_task_id TEXT NOT NULL,
            PRIMARY KEY (run_id, task_id, depends_on_task_id)
        );
        CREATE TABLE task_attempts (
            attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_no INTEGER NOT NULL,
            adapter_name TEXT NOT NULL,
            adapter_version TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            finished_at REAL,
            exit_code INTEGER,
            contract_status TEXT,
            result_json TEXT,
            git_facts_json TEXT,
            scope_violations_json TEXT,
            log_path TEXT
        );
        CREATE TABLE reviews (
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_no INTEGER NOT NULL,
            decision TEXT NOT NULL,
            feedback TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT INTO runs VALUES ('r1', 'D:/repo', 'main', 'old goal', 'ACTIVE', 1.0, 2.0);
        INSERT INTO tasks VALUES ('t1', 'r1', 'Old', 'Desc', 'codex', 'worker', NULL, 'REVIEW', '["src/"]', 0, 2, NULL, NULL, NULL, NULL, NULL, 1.0, 2.0);
        INSERT INTO reviews (run_id, task_id, attempt_no, decision, feedback, created_at)
        VALUES ('r1', 't1', 1, 'request_changes', 'legacy note', 1.5);
        """
    )
    conn.commit()
    conn.close()

    db = ProjectDB(db_path)
    run = db.get_run("r1")
    assert run is not None
    assert run["auto_review"] == 0
    assert run["auto_rework"] == 0

    revs = db.get_reviews("r1", "t1")
    assert len(revs) == 1
    assert revs[0]["feedback"] == "legacy note"
    assert revs[0]["issues"] == []

    nid = db.add_notification("r1", "t1", "error", "TEST", "Needs attention")
    assert len(db.list_notifications("r1")) == 1
    assert db.ack_notification(nid) is True
    assert db.list_notifications("r1") == []


def test_mcp_stdio_v02b_parallel_review_and_notification_tools(
    isolated_home: Path, temp_repo: Path
) -> None:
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

                plan_res = await session.call_tool(
                    "orchestrator_submit_plan",
                    {
                        "repo_path": str(temp_repo),
                        "goal": "V0.2b MCP tools test",
                        "tasks": [
                            {
                                "id": "a",
                                "title": "Task A",
                                "description": "Edit src/a.py",
                                "scope": ["src/a.py"],
                                "depends_on": [],
                                "adapter": "mock",
                            },
                            {
                                "id": "b",
                                "title": "Task B",
                                "description": "Edit README.md",
                                "scope": ["README.md"],
                                "depends_on": [],
                                "adapter": "mock",
                            },
                        ],
                    },
                )
                run_id = json.loads(plan_res.content[0].text)["run_id"]

                dr_res = await session.call_tool(
                    "app_dispatch_ready",
                    {"repo_path": str(temp_repo), "run_id": run_id},
                )
                dr_payload = dr_res.structured_content or json.loads(dr_res.content[0].text)
                assert len(dr_payload["dispatch_result"]["dispatched_tasks"]) == 2

                for _ in range(10):
                    wa = await session.call_tool(
                        "orchestrator_wait_any",
                        {"repo_path": str(temp_repo), "run_id": run_id, "timeout_sec": 10},
                    )
                    wa_payload = json.loads(wa.content[0].text)
                    if not wa_payload["active_task_ids"]:
                        break

                rev_res = await session.call_tool(
                    "orchestrator_run_review",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "a",
                        "reviewer_adapter": "mock",
                    },
                )
                assert json.loads(rev_res.content[0].text)["started"] is True

                for _ in range(10):
                    wa2 = await session.call_tool(
                        "orchestrator_wait_any",
                        {"repo_path": str(temp_repo), "run_id": run_id, "timeout_sec": 10},
                    )
                    wa2_payload = json.loads(wa2.content[0].text)
                    if not wa2_payload["active_review_task_ids"]:
                        break

                snap_res = await session.call_tool(
                    "orchestrator_get_snapshot",
                    {"repo_path": str(temp_repo), "run_id": run_id},
                )
                snap_payload = snap_res.structured_content or json.loads(snap_res.content[0].text)
                by_id = {t["id"]: t for t in snap_payload["tasks"]}
                assert by_id["a"]["status"] == "APPROVED"

    asyncio.run(_run())
