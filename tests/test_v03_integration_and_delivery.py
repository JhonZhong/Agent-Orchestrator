"""V0.3 tests: automated branch integration, test verification, rollback & rework, and delivery report."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_orchestrator.orchestrator import Orchestrator


def _commit_integration_config(repo: Path, test_cmds: list[list[str]]) -> None:
    cfg = {
        "integration_tests": test_cmds,
    }
    import yaml

    (repo / ".agent-orchestrator.yaml").write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".agent-orchestrator.yaml"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: add orchestrator integration tests"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _wait_until_idle(orch: Orchestrator, repo: Path, run_id: str, timeout_sec: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout_sec
    last_wait: dict = {}
    while time.monotonic() < deadline:
        last_wait = orch.wait_any(str(repo), run_id, timeout_sec=5)
        if (
            not last_wait["active_task_ids"]
            and not last_wait["active_review_task_ids"]
            and not last_wait["active_integration_task_ids"]
        ):
            return last_wait
    return last_wait


def test_v03_full_auto_parallel_integrate_and_delivery(
    isolated_home: Path, temp_repo: Path
) -> None:
    """Two parallel tasks + one downstream dependent run end-to-end through auto_review & auto_integrate."""
    _commit_integration_config(
        temp_repo,
        [
            [
                sys.executable,
                "-c",
                (
                    "import pathlib; "
                    "a = pathlib.Path('src/mod_a.py'); "
                    "b = pathlib.Path('src/mod_b.py'); "
                    "c = pathlib.Path('src/mod_c.py'); "
                    "assert (not c.exists()) or (a.exists() and b.exists() and 'C_OK' in c.read_text())"
                ),
            ]
        ],
    )

    orch = Orchestrator(home=isolated_home)
    orch.global_config["reviewer_adapter"] = "mock"
    orch.set_mock_behavior("t1", {"file": "src/mod_a.py", "content": "FLAG = 'A_OK'\n"})
    orch.set_mock_behavior("t1:review", {"mode": "review_approve"})
    orch.set_mock_behavior("t2", {"file": "src/mod_b.py", "content": "FLAG = 'B_OK'\n"})
    orch.set_mock_behavior("t2:review", {"mode": "review_approve"})
    orch.set_mock_behavior(
        "t3",
        {
            "file": "src/mod_c.py",
            "content": "from mod_a import FLAG as A\nfrom mod_b import FLAG as B\nALL = A + '+' + B + '+C_OK'\n",
        },
    )
    orch.set_mock_behavior("t3:review", {"mode": "review_approve"})

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Parallel + downstream full-auto delivery",
        tasks=[
            {
                "id": "t1",
                "title": "Add mod_a",
                "description": "Write src/mod_a.py",
                "scope": ["src/mod_a.py"],
                "depends_on": [],
                "adapter": "mock",
            },
            {
                "id": "t2",
                "title": "Add mod_b",
                "description": "Write src/mod_b.py",
                "scope": ["src/mod_b.py"],
                "depends_on": [],
                "adapter": "mock",
            },
            {
                "id": "t3",
                "title": "Combine mod_a & mod_b in mod_c",
                "description": "Write src/mod_c.py",
                "scope": ["src/mod_c.py"],
                "depends_on": ["t1", "t2"],
                "adapter": "mock",
            },
        ],
        auto_review=True,
        auto_rework=True,
        auto_integrate=True,
    )
    run_id = plan["run_id"]
    int_branch = plan["integration_branch"]
    assert int_branch == f"orch/{run_id}/integration"

    disp = orch.dispatch_ready(str(temp_repo), run_id, async_mode=True)
    assert len(disp["dispatched_tasks"]) == 2

    # Wait loop across parallel t1/t2 -> review -> merge -> t3 auto-dispatch -> review -> merge.
    deadline = time.monotonic() + 30.0
    snap: dict = {}
    while time.monotonic() < deadline:
        _wait_until_idle(orch, temp_repo, run_id, timeout_sec=10.0)
        snap = orch.get_snapshot(str(temp_repo), run_id=run_id)
        if snap["run"]["status"] == "COMPLETED":
            break
        # t1 and t2 each unlock t3 only after both reach MERGED; second dispatch_ready covers any edge timing.
        ready_ids = [t["id"] for t in snap["tasks"] if t["status"] == "READY"]
        if ready_ids:
            orch.dispatch_ready(str(temp_repo), run_id, async_mode=True)
        else:
            time.sleep(0.1)

    assert snap["run"]["status"] == "COMPLETED"
    assert all(t["status"] == "MERGED" for t in snap["tasks"])
    # Merged worktrees are auto-cleaned when auto_cleanup_merged=True (default).
    assert all(t["worktree_path"] is None for t in snap["tasks"])
    assert snap["delivery_summary"] is not None
    assert snap["delivery_summary"]["integration_branch"] == int_branch
    assert snap["delivery_summary"]["commit_count"] >= 3
    assert set(snap["delivery_summary"]["changed_files"]) >= {
        "src/mod_a.py",
        "src/mod_b.py",
        "src/mod_c.py",
    }

    report = orch.get_delivery_report(str(temp_repo), run_id)
    assert report["ready_for_merge"] is True
    assert report["run_status"] == "COMPLETED"
    assert report["delivery_summary"]["merge_command"] == f"git merge --no-ff {int_branch}"
    assert len(report["integrations"]) == 3
    assert all(ig["status"] == "MERGED" for ig in report["integrations"])
    assert all(
        ig["test_results"] and all(tr["passed"] for tr in ig["test_results"])
        for ig in report["integrations"]
    )


def test_v03_integration_test_failure_rollback_and_rework(
    isolated_home: Path, temp_repo: Path
) -> None:
    """Failed integration test rolls back integration branch cleanly and reworks task to MERGED."""
    _commit_integration_config(
        temp_repo,
        [
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys; "
                    "p = pathlib.Path('src/feature.py'); "
                    "assert p.exists(), 'missing feature.py'; "
                    "ns = {}; exec(p.read_text(), ns); "
                    "assert ns['get_value']() == 2, f'expected 2 got {ns[\"get_value\"]()}'"
                ),
            ]
        ],
    )

    orch = Orchestrator(home=isolated_home)
    orch.set_mock_behavior("t1", {"file": "src/feature.py", "content": "def get_value():\n    return 1\n"})
    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Test failure rollback & rework",
        tasks=[
            {
                "id": "t1",
                "title": "Implement get_value() == 2",
                "description": "Edit src/feature.py",
                "scope": ["src/feature.py"],
                "depends_on": [],
                "adapter": "mock",
            }
        ],
        auto_review=False,
        auto_rework=False,
        auto_integrate=False,
    )
    run_id = plan["run_id"]
    int_branch = plan["integration_branch"]
    initial_int_sha = subprocess.run(
        ["git", "rev-parse", int_branch], cwd=str(temp_repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    orch.dispatch_task(str(temp_repo), run_id, "t1", async_mode=False)
    orch.submit_review(str(temp_repo), run_id, "t1", decision="approve", feedback="looks ok before test")

    # Attempt 1 integration fails tests and rolls back integration_branch.
    int_res_1 = orch.integrate_task(str(temp_repo), run_id, "t1", auto_rework=False, async_mode=False)
    assert int_res_1["started"] is True
    assert int_res_1["integration"]["status"] == "TEST_FAILED"
    assert int_res_1["integration"]["pre_merge_sha"] == initial_int_sha

    after_fail_int_sha = subprocess.run(
        ["git", "rev-parse", int_branch], cwd=str(temp_repo), check=True, capture_output=True, text=True
    ).stdout.strip()
    assert after_fail_int_sha == initial_int_sha

    dbg1 = orch.get_task_debug(str(temp_repo), run_id, "t1")
    assert dbg1["task"]["status"] == "READY"
    assert dbg1["task"]["retry_count"] == 1
    assert any(rv["reviewer_adapter"] == "integration" and rv["decision"] == "request_changes" for rv in dbg1["reviews"])
    assert len(dbg1["integrations"]) == 1
    assert dbg1["integrations"][0]["status"] == "TEST_FAILED"

    # Rework t1 with the right value, re-approve, and integrate cleanly.
    orch.set_mock_behavior("t1", {"file": "src/feature.py", "content": "def get_value():\n    return 2\n"})
    orch.dispatch_task(str(temp_repo), run_id, "t1", async_mode=False)
    orch.submit_review(str(temp_repo), run_id, "t1", decision="approve", feedback="fixed return value")
    int_res_2 = orch.integrate_task(str(temp_repo), run_id, "t1", auto_rework=False, async_mode=False)
    assert int_res_2["status"] == "MERGED"
    assert int_res_2["integration"]["status"] == "MERGED"

    snap = orch.get_snapshot(str(temp_repo), run_id=run_id)
    assert snap["tasks"][0]["status"] == "MERGED"
    # Manual run with auto_integrate=False also marks run COMPLETED once all tasks reach APPROVED/MERGED.
    assert snap["run"]["status"] == "COMPLETED"
    report = orch.get_delivery_report(str(temp_repo), run_id)
    assert report["ready_for_merge"] is True
    assert "src/feature.py" in report["delivery_summary"]["changed_files"]


def test_v03_merge_conflict_abort_rework_and_circuit_breaker(
    isolated_home: Path, temp_repo: Path
) -> None:
    """Verify merge conflict aborts cleanly, supports rework reset_branch=True, and trips NEEDS_HUMAN circuit breaker."""
    orch = Orchestrator(home=isolated_home)
    orch.set_mock_behavior("t1", {"file": "src/shared.py", "content": "VAL = 'from_t1'\n"})
    orch.set_mock_behavior("t2", {"file": "src/shared.py", "content": "VAL = 'from_t2'\n"})
    orch.set_mock_behavior("t3", {"file": "src/shared.py", "content": "VAL = 'from_t3'\n"})

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Conflict detection & circuit breaker",
        tasks=[
            {
                "id": "t1",
                "title": "Write shared from t1",
                "description": "Edit src/shared.py",
                "scope": ["src/shared.py"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 1,
            },
            {
                "id": "t2",
                "title": "Conflicting edit (reworkable)",
                "description": "Edit src/shared.py cleanly on rework",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 2,
            },
            {
                "id": "t3",
                "title": "Conflicting edit (zero retries)",
                "description": "Edit src/shared.py with max_retries=0",
                "scope": ["src/shared.py"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 0,
            },
        ],
        auto_integrate=True,
    )
    run_id = plan["run_id"]
    int_branch = plan["integration_branch"]

    # Dispatch all 3 before any merges so t2 and t3 diverge from the base commit.
    orch.dispatch_task(str(temp_repo), run_id, "t1", async_mode=False)
    orch.dispatch_task(str(temp_repo), run_id, "t2", async_mode=False)
    orch.dispatch_task(str(temp_repo), run_id, "t3", async_mode=False)

    # Approve and merge t1 first.
    orch.submit_review(str(temp_repo), run_id, "t1", decision="approve")
    _wait_until_idle(orch, temp_repo, run_id)
    assert orch.get_task_debug(str(temp_repo), run_id, "t1")["task"]["status"] == "MERGED"

    # t3 has max_retries=0 -> conflict immediately trips NEEDS_HUMAN + MERGE_CONFLICT notification.
    orch.submit_review(str(temp_repo), run_id, "t3", decision="approve")
    _wait_until_idle(orch, temp_repo, run_id)
    dbg3 = orch.get_task_debug(str(temp_repo), run_id, "t3")
    assert dbg3["task"]["status"] == "NEEDS_HUMAN"
    assert dbg3["integrations"][0]["status"] == "CONFLICT"
    assert "src/shared.py" in dbg3["integrations"][0]["conflict_files"]
    snap_after_t3 = orch.get_snapshot(str(temp_repo), run_id=run_id)
    assert any(n["code"] == "MERGE_CONFLICT" and n["task_id"] == "t3" for n in snap_after_t3["notifications"])

    # Integration branch remains clean (still t1's version).
    t1_file = subprocess.run(
        ["git", "show", f"{int_branch}:src/shared.py"],
        cwd=str(temp_repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "from_t1" in t1_file

    # t2 has max_retries=2 -> conflict sends it to READY so rework re-branches from latest integration_branch!
    orch.submit_review(str(temp_repo), run_id, "t2", decision="approve")
    _wait_until_idle(orch, temp_repo, run_id)
    dbg2 = orch.get_task_debug(str(temp_repo), run_id, "t2")
    assert dbg2["task"]["status"] == "READY"
    assert dbg2["task"]["retry_count"] == 1

    # Rework t2 to write a non-conflicting file src/t2_extra.py from the updated integration_branch tip.
    orch.set_mock_behavior("t2", {"file": "src/t2_extra.py", "content": "EXTRA = True\n"})
    orch.dispatch_task(str(temp_repo), run_id, "t2", async_mode=False)
    orch.submit_review(str(temp_repo), run_id, "t2", decision="approve")
    _wait_until_idle(orch, temp_repo, run_id)
    assert orch.get_task_debug(str(temp_repo), run_id, "t2")["task"]["status"] == "MERGED"


def test_v03_mcp_stdio_integrate_and_delivery_report(
    isolated_home: Path, temp_repo: Path
) -> None:
    """Real Stdio MCP session tests orchestrator_integrate_task, app_task_action(integrate), & orchestrator_get_delivery_report."""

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
                        "goal": "V0.3 MCP stdio integrate via app_task_action",
                        "auto_integrate": False,
                        "tasks": [
                            {
                                "id": "t1",
                                "title": "Add src/output.txt",
                                "description": "Edit src/",
                                "scope": ["src/"],
                                "depends_on": [],
                                "adapter": "mock",
                            }
                        ],
                    },
                )
                run_id = json.loads(plan_res.content[0].text)["run_id"]

                await session.call_tool(
                    "orchestrator_dispatch_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1"},
                )
                await session.call_tool(
                    "orchestrator_wait_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1", "timeout_sec": 15},
                )
                await session.call_tool(
                    "orchestrator_submit_review",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "decision": "approve",
                        "feedback": "ok",
                    },
                )

                int_res = await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "integrate",
                    },
                )
                int_payload = json.loads(int_res.content[0].text)
                assert int_payload["ok"] is True

                for _ in range(10):
                    w_res = await session.call_tool(
                        "orchestrator_wait_any",
                        {"repo_path": str(temp_repo), "run_id": run_id, "timeout_sec": 15},
                    )
                    w = json.loads(w_res.content[0].text)
                    if not w["active_integration_task_ids"]:
                        break

                rep_res = await session.call_tool(
                    "orchestrator_get_delivery_report",
                    {"repo_path": str(temp_repo), "run_id": run_id},
                )
                rep = json.loads(rep_res.content[0].text)
                assert rep["ready_for_merge"] is True
                assert rep["run_status"] == "COMPLETED"
                assert rep["tasks"][0]["status"] == "MERGED"
                assert rep["delivery_summary"]["integration_branch"] == f"orch/{run_id}/integration"

                # Second run verifies orchestrator_integrate_task tool directly over MCP.
                plan2_res = await session.call_tool(
                    "orchestrator_submit_plan",
                    {
                        "repo_path": str(temp_repo),
                        "goal": "V0.3 MCP stdio orchestrator_integrate_task",
                        "auto_integrate": False,
                        "tasks": [
                            {
                                "id": "t1",
                                "title": "Add src/output.txt",
                                "description": "Edit src/",
                                "scope": ["src/"],
                                "depends_on": [],
                                "adapter": "mock",
                            }
                        ],
                    },
                )
                run_id_2 = json.loads(plan2_res.content[0].text)["run_id"]
                await session.call_tool(
                    "orchestrator_dispatch_task",
                    {"repo_path": str(temp_repo), "run_id": run_id_2, "task_id": "t1"},
                )
                await session.call_tool(
                    "orchestrator_wait_task",
                    {"repo_path": str(temp_repo), "run_id": run_id_2, "task_id": "t1", "timeout_sec": 15},
                )
                await session.call_tool(
                    "orchestrator_submit_review",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id_2,
                        "task_id": "t1",
                        "decision": "approve",
                        "feedback": "ok",
                    },
                )
                int2_res = await session.call_tool(
                    "orchestrator_integrate_task",
                    {"repo_path": str(temp_repo), "run_id": run_id_2, "task_id": "t1"},
                )
                int2_payload = json.loads(int2_res.content[0].text)
                assert int2_payload["started"] is True
                for _ in range(10):
                    w2 = json.loads(
                        (
                            await session.call_tool(
                                "orchestrator_wait_any",
                                {"repo_path": str(temp_repo), "run_id": run_id_2, "timeout_sec": 15},
                            )
                        ).content[0].text
                    )
                    if not w2["active_integration_task_ids"]:
                        break
                rep2 = json.loads(
                    (
                        await session.call_tool(
                            "orchestrator_get_delivery_report",
                            {"repo_path": str(temp_repo), "run_id": run_id_2},
                        )
                    ).content[0].text
                )
                assert rep2["ready_for_merge"] is True
                assert rep2["tasks"][0]["status"] == "MERGED"

    asyncio.run(_run())
