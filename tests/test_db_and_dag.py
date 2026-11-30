"""Tests for SQLite WAL state machine, DAG validation, lease recovery, and circuit breaker."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_orchestrator.db import ProjectDB, validate_dag
from agent_orchestrator.models import TaskStatus
from agent_orchestrator.orchestrator import Orchestrator


def test_dag_validation_rejects_cycles_and_unknown_deps() -> None:
    order = validate_dag(
        [
            {"id": "t1", "depends_on": []},
            {"id": "t2", "depends_on": ["t1"]},
            {"id": "t3", "depends_on": ["t2"]},
        ]
    )
    assert order == ["t1", "t2", "t3"]

    with pytest.raises(ValueError, match="Cycle detected"):
        validate_dag(
            [
                {"id": "a", "depends_on": ["b"]},
                {"id": "b", "depends_on": ["a"]},
            ]
        )

    with pytest.raises(ValueError, match="unknown task"):
        validate_dag([{"id": "a", "depends_on": ["missing"]}])


def test_dependency_unlocking_and_stale_lease_recovery(tmp_path: Path) -> None:
    db = ProjectDB(tmp_path / "state.db")
    db.create_run_with_tasks(
        run_id="run-1",
        repo_path=str(tmp_path / "repo"),
        base_branch="main",
        goal="test",
        tasks=[
            {"id": "t1", "title": "First", "description": "d1", "scope": ["src/a.py"], "depends_on": []},
            {"id": "t2", "title": "Second", "description": "d2", "scope": ["src/b.py"], "depends_on": ["t1"]},
        ],
        default_adapter="mock",
        default_max_retries=1,
    )

    t1 = db.get_task("run-1", "t1")
    t2 = db.get_task("run-1", "t2")
    assert t1 is not None and t1["status"] == TaskStatus.READY.value
    assert t2 is not None and t2["status"] == TaskStatus.PENDING.value

    # Simulate an orphaned RUNNING task whose PID is dead and lease expired.
    db.record_attempt_start("run-1", "t1", "mock", "0.1", "fake.log")
    db.update_task_fields(
        "run-1",
        "t1",
        status=TaskStatus.RUNNING.value,
        worker_pid=999999,
        lease_expires_at=time.time() - 10,
    )
    recovered = db.recover_stale_runs(lambda _pid: False)
    assert len(recovered) == 1
    assert recovered[0]["new_status"] == TaskStatus.READY.value
    t1_after = db.get_task("run-1", "t1")
    assert t1_after is not None and t1_after["retry_count"] == 1
    assert t1_after["last_error"] == "ORPHANED_OR_LEASE_EXPIRED"

    # Second crash hits max_retries=1 -> NEEDS_HUMAN, downstream t2 becomes BLOCKED.
    db.update_task_fields(
        "run-1",
        "t1",
        status=TaskStatus.RUNNING.value,
        worker_pid=999999,
        lease_expires_at=time.time() - 10,
    )
    recovered2 = db.recover_stale_runs(lambda _pid: False)
    assert recovered2[0]["new_status"] == TaskStatus.NEEDS_HUMAN.value
    t2_after = db.get_task("run-1", "t2")
    assert t2_after is not None and t2_after["status"] == TaskStatus.BLOCKED.value


def test_retry_circuit_breaker_on_execution_failure(isolated_home: Path, temp_repo: Path) -> None:
    orch = Orchestrator(isolated_home)
    plan = orch.submit_plan(
        repo_path=str(temp_repo),
        goal="fail repeatedly",
        tasks=[
            {
                "id": "fail_task",
                "title": "Failing task",
                "description": "Always fails",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
                "max_retries": 1,
            }
        ],
    )
    run_id = plan["run_id"]
    orch.set_mock_behavior("fail_task", {"mode": "fail"})

    r1 = orch.dispatch_task(str(temp_repo), run_id, "fail_task", async_mode=False)
    assert r1["status"] == TaskStatus.FAILED.value

    r2 = orch.dispatch_task(str(temp_repo), run_id, "fail_task", async_mode=False)
    assert r2["status"] == TaskStatus.NEEDS_HUMAN.value
