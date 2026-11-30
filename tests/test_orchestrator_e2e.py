"""End-to-end Orchestrator workflow tests using MockAdapter and real Git worktrees."""

from __future__ import annotations

from pathlib import Path

from agent_orchestrator.models import ContractStatus, RunStatus, TaskStatus
from agent_orchestrator.orchestrator import Orchestrator


def test_end_to_end_dispatch_review_rework_approve_and_cleanup(
    isolated_home: Path, temp_repo: Path
) -> None:
    orch = Orchestrator(isolated_home)

    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="Build feature and docs",
        tasks=[
            {
                "id": "impl",
                "title": "Implement core module",
                "description": "Add helper function",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 2,
            },
            {
                "id": "docs",
                "title": "Update README",
                "description": "Document new helper",
                "scope": ["README.md"],
                "depends_on": ["impl"],
                "adapter": "mock",
            },
        ],
    )
    run_id = plan["run_id"]

    # Attempt 1: Mock touches a file outside declared scope -> flagged in review.
    orch.set_mock_behavior(
        "impl",
        {
            "file": "src/helper.py",
            "content": "def helper():\n    return 1\n",
            "extra_files": [{"file": "OUTSIDE_SCOPE.txt", "content": "oops\n"}],
        },
    )
    disp = orch.dispatch_task(str(temp_repo), run_id, "impl", async_mode=True)
    assert disp["dispatched"] is True
    assert disp["status"] == TaskStatus.RUNNING.value

    wait_res = orch.wait_task(str(temp_repo), run_id, "impl", timeout_sec=15)
    assert wait_res["status"] == TaskStatus.REVIEW.value
    assert wait_res["contract_status"] == ContractStatus.VALID.value
    assert wait_res["scope_violations"] == ["OUTSIDE_SCOPE.txt"]

    rev = orch.get_task_review(str(temp_repo), run_id, "impl")
    assert "OUTSIDE_SCOPE.txt" in rev["scope_violations"]
    assert "def helper" in rev["diff"]

    # Manager requests changes -> re-queues impl as READY with retry_count=1.
    req_chg = orch.submit_review(
        str(temp_repo),
        run_id,
        "impl",
        decision="request_changes",
        feedback="Remove OUTSIDE_SCOPE.txt and keep changes inside src/",
    )
    assert req_chg["status"] == TaskStatus.READY.value
    assert req_chg["retry_count"] == 1
    assert req_chg["circuit_breaker_triggered"] is False

    # Attempt 2: Rework stays within scope (only writes src/helper.py; prompt includes feedback).
    orch.set_mock_behavior(
        "impl",
        {
            "file": "src/helper.py",
            "content": "def helper():\n    return 42\n",
            "write_result": False,  # Also verify PARTIAL_CONTRACT fallback
        },
    )
    orch.dispatch_task(str(temp_repo), run_id, "impl", async_mode=False)
    rev2 = orch.get_task_review(str(temp_repo), run_id, "impl")
    assert rev2["contract_status"] == ContractStatus.PARTIAL_CONTRACT.value
    prompt_written = (Path(rev2["worktree_path"]) / ".orchestrator" / "prompt.md").read_text(
        encoding="utf-8"
    )
    assert "Remove OUTSIDE_SCOPE.txt" in prompt_written

    # Approve impl -> unlocks 'docs' task.
    app = orch.submit_review(str(temp_repo), run_id, "impl", decision="approve", feedback="LGTM")
    assert app["status"] == TaskStatus.APPROVED.value
    assert app["newly_ready_tasks"] == ["docs"]

    # Complete 'docs' -> run reaches COMPLETED.
    orch.set_mock_behavior("docs", {"file": "README.md", "content": "# Updated\n"})
    orch.dispatch_task(str(temp_repo), run_id, "docs", async_mode=False)
    app_docs = orch.submit_review(str(temp_repo), run_id, "docs", decision="approve")
    assert app_docs["run_status"] == RunStatus.COMPLETED.value

    # Cleanup both worktrees cleanly.
    cl1 = orch.cancel_or_cleanup(str(temp_repo), run_id, "impl", action="cleanup", delete_branch=True)
    cl2 = orch.cancel_or_cleanup(str(temp_repo), run_id, "docs", action="cleanup", delete_branch=True)
    assert not Path(cl1["removed_worktree"]).exists()
    assert not Path(cl2["removed_worktree"]).exists()
