"""SQLite WAL state store, DAG validator, and lease recovery."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .models import RunStatus, TaskStatus


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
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
    PRIMARY KEY (run_id, task_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_deps (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    PRIMARY KEY (run_id, task_id, depends_on_task_id),
    FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE,
    FOREIGN KEY (run_id, depends_on_task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_attempts (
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
    log_path TEXT,
    FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    decision TEXT NOT NULL,
    feedback TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE
);
"""


def validate_dag(tasks: list[dict[str, Any]]) -> list[str]:
    """Validate task IDs, dependencies, and acyclicity; return topological order."""
    ids = [t["id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate task IDs detected in plan")
    id_set = set(ids)

    indegree: dict[str, int] = {tid: 0 for tid in ids}
    dependents: dict[str, list[str]] = {tid: [] for tid in ids}

    for task in tasks:
        tid = task["id"]
        for dep in task.get("depends_on", []):
            if dep == tid:
                raise ValueError(f"Task '{tid}' cannot depend on itself")
            if dep not in id_set:
                raise ValueError(f"Task '{tid}' depends on unknown task '{dep}'")
            indegree[tid] += 1
            dependents[dep].append(tid)

    queue: deque[str] = deque(tid for tid, deg in indegree.items() if deg == 0)
    order: list[str] = []
    while queue:
        current = queue.popleft()
        order.append(current)
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(ids):
        raise ValueError("Cycle detected in task dependencies (DAG validation failed)")
    return order


class ProjectDB:
    """Thread-safe SQLite WAL state store isolated per project."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_run_with_tasks(
        self,
        run_id: str,
        repo_path: str,
        base_branch: str,
        goal: str,
        tasks: list[dict[str, Any]],
        default_adapter: str,
        default_max_retries: int,
    ) -> None:
        validate_dag(tasks)
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, repo_path, base_branch, goal, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, repo_path, base_branch, goal, RunStatus.ACTIVE.value, now, now),
            )
            for task in tasks:
                deps = task.get("depends_on", [])
                initial_status = TaskStatus.READY.value if not deps else TaskStatus.PENDING.value
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, run_id, title, description, adapter, role, model,
                        status, scope_json, retry_count, max_retries, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        task["id"],
                        run_id,
                        task["title"],
                        task["description"],
                        task.get("adapter") or default_adapter,
                        task.get("role") or "worker",
                        task.get("model"),
                        initial_status,
                        json.dumps(task["scope"], ensure_ascii=False),
                        int(task["max_retries"]) if task.get("max_retries") is not None else default_max_retries,
                        now,
                        now,
                    ),
                )
            for task in tasks:
                for dep in task.get("depends_on", []):
                    conn.execute(
                        "INSERT INTO task_deps (run_id, task_id, depends_on_task_id) VALUES (?, ?, ?)",
                        (run_id, task["id"], dep),
                    )

    def _row_to_task(self, row: sqlite3.Row, deps: list[str] | None = None) -> dict[str, Any]:
        d = dict(row)
        d["scope"] = json.loads(d.pop("scope_json"))
        if deps is not None:
            d["depends_on"] = deps
        return d

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return dict(row) if row else None

    def get_latest_run(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
            return dict(row) if row else None

    def list_tasks(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY rowid ASC", (run_id,)
            ).fetchall()
            dep_rows = conn.execute(
                "SELECT task_id, depends_on_task_id FROM task_deps WHERE run_id = ?", (run_id,)
            ).fetchall()
        deps_map: dict[str, list[str]] = {}
        for dr in dep_rows:
            deps_map.setdefault(dr["task_id"], []).append(dr["depends_on_task_id"])
        return [self._row_to_task(r, deps_map.get(r["task_id"], [])) for r in rows]

    def get_task(self, run_id: str, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?", (run_id, task_id)
            ).fetchone()
            if not row:
                return None
            dep_rows = conn.execute(
                "SELECT depends_on_task_id FROM task_deps WHERE run_id = ? AND task_id = ?",
                (run_id, task_id),
            ).fetchall()
        return self._row_to_task(row, [r["depends_on_task_id"] for r in dep_rows])

    def update_task_fields(self, run_id: str, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [run_id, task_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE run_id = ? AND task_id = ?",
                values,
            )

    def update_run_status(self, run_id: str, status: RunStatus) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status.value, time.time(), run_id),
            )

    def record_attempt_start(
        self,
        run_id: str,
        task_id: str,
        adapter_name: str,
        adapter_version: str,
        log_path: str,
    ) -> int:
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) AS max_no FROM task_attempts WHERE run_id = ? AND task_id = ?",
                (run_id, task_id),
            ).fetchone()
            attempt_no = int(row["max_no"]) + 1
            conn.execute(
                """
                INSERT INTO task_attempts (
                    run_id, task_id, attempt_no, adapter_name, adapter_version, started_at, log_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, task_id, attempt_no, adapter_name, adapter_version, now, log_path),
            )
            return attempt_no

    def record_attempt_finish(
        self,
        run_id: str,
        task_id: str,
        attempt_no: int,
        exit_code: int,
        contract_status: str,
        result_json: dict[str, Any] | None,
        git_facts_json: dict[str, Any] | None,
        scope_violations: list[str],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE task_attempts
                SET finished_at = ?, exit_code = ?, contract_status = ?,
                    result_json = ?, git_facts_json = ?, scope_violations_json = ?
                WHERE run_id = ? AND task_id = ? AND attempt_no = ?
                """,
                (
                    time.time(),
                    exit_code,
                    contract_status,
                    json.dumps(result_json, ensure_ascii=False) if result_json is not None else None,
                    json.dumps(git_facts_json, ensure_ascii=False) if git_facts_json is not None else None,
                    json.dumps(scope_violations, ensure_ascii=False),
                    run_id,
                    task_id,
                    attempt_no,
                ),
            )

    def get_latest_attempt(self, run_id: str, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM task_attempts
                WHERE run_id = ? AND task_id = ?
                ORDER BY attempt_no DESC LIMIT 1
                """,
                (run_id, task_id),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["result"] = json.loads(d.pop("result_json")) if d.get("result_json") else None
        d["git_facts"] = json.loads(d.pop("git_facts_json")) if d.get("git_facts_json") else None
        d["scope_violations"] = (
            json.loads(d.pop("scope_violations_json")) if d.get("scope_violations_json") else []
        )
        return d

    def add_review(
        self, run_id: str, task_id: str, attempt_no: int, decision: str, feedback: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reviews (run_id, task_id, attempt_no, decision, feedback, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, task_id, attempt_no, decision, feedback, time.time()),
            )

    def get_reviews(self, run_id: str, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reviews WHERE run_id = ? AND task_id = ? ORDER BY review_id ASC",
                (run_id, task_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def unlock_ready_tasks(self, run_id: str) -> list[str]:
        """Recompute PENDING/BLOCKED tasks based on dependency statuses; return newly READY task IDs."""
        newly_ready: list[str] = []
        with self._connect() as conn:
            rows = conn.execute("SELECT task_id, status FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
            status_map = {r["task_id"]: r["status"] for r in rows}
            dep_rows = conn.execute(
                "SELECT task_id, depends_on_task_id FROM task_deps WHERE run_id = ?", (run_id,)
            ).fetchall()
            deps_map: dict[str, list[str]] = {}
            for dr in dep_rows:
                deps_map.setdefault(dr["task_id"], []).append(dr["depends_on_task_id"])

            now = time.time()
            # Iterate until fixed point so cascading BLOCKED propagates accurately.
            changed = True
            while changed:
                changed = False
                for tid, status in list(status_map.items()):
                    if status not in {TaskStatus.PENDING.value, TaskStatus.BLOCKED.value}:
                        continue
                    deps = deps_map.get(tid, [])
                    dep_statuses = [status_map[d] for d in deps]
                    if any(
                        ds in {TaskStatus.FAILED.value, TaskStatus.NEEDS_HUMAN.value, TaskStatus.BLOCKED.value}
                        for ds in dep_statuses
                    ):
                        new_status = TaskStatus.BLOCKED.value
                    elif all(ds in {TaskStatus.APPROVED.value, TaskStatus.MERGED.value} for ds in dep_statuses):
                        new_status = TaskStatus.READY.value
                    else:
                        new_status = TaskStatus.PENDING.value

                    if new_status != status:
                        status_map[tid] = new_status
                        conn.execute(
                            "UPDATE tasks SET status = ?, updated_at = ? WHERE run_id = ? AND task_id = ?",
                            (new_status, now, run_id, tid),
                        )
                        changed = True
                        if new_status == TaskStatus.READY.value:
                            newly_ready.append(tid)

        self._refresh_run_status(run_id)
        return newly_ready

    def _refresh_run_status(self, run_id: str) -> None:
        tasks = self.list_tasks(run_id)
        if not tasks:
            return
        statuses = {t["status"] for t in tasks}
        if all(s in {TaskStatus.APPROVED.value, TaskStatus.MERGED.value} for s in statuses):
            self.update_run_status(run_id, RunStatus.COMPLETED)
        elif TaskStatus.NEEDS_HUMAN.value in statuses:
            self.update_run_status(run_id, RunStatus.NEEDS_HUMAN)
        else:
            self.update_run_status(run_id, RunStatus.ACTIVE)

    def recover_stale_runs(
        self,
        is_pid_alive_fn: Callable[[int], bool],
        active_task_keys: set[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Recover orphaned RUNNING tasks whose worker PID died or lease expired."""
        recovered: list[dict[str, Any]] = []
        now = time.time()
        active_keys = active_task_keys or set()
        affected_runs: set[str] = set()

        with self._connect() as conn:
            running_rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ?", (TaskStatus.RUNNING.value,)
            ).fetchall()

            for row in running_rows:
                run_id = row["run_id"]
                task_id = row["task_id"]
                pid = row["worker_pid"]
                lease_exp = row["lease_expires_at"]
                in_memory_active = (run_id, task_id) in active_keys

                pid_dead = pid is not None and not is_pid_alive_fn(int(pid))
                lease_expired = lease_exp is not None and now > float(lease_exp)
                missing_pid = pid is None and not in_memory_active

                if not (pid_dead or lease_expired or missing_pid):
                    continue

                reason = "ORPHANED_OR_LEASE_EXPIRED"
                retry_count = int(row["retry_count"])
                max_retries = int(row["max_retries"])
                if retry_count < max_retries:
                    new_retry = retry_count + 1
                    new_status = TaskStatus.READY.value
                else:
                    new_retry = retry_count
                    new_status = TaskStatus.NEEDS_HUMAN.value

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, retry_count = ?, worker_pid = NULL,
                        lease_expires_at = NULL, last_error = ?, updated_at = ?
                    WHERE run_id = ? AND task_id = ?
                    """,
                    (new_status, new_retry, reason, now, run_id, task_id),
                )
                conn.execute(
                    """
                    UPDATE task_attempts
                    SET finished_at = ?, exit_code = COALESCE(exit_code, -1),
                        contract_status = COALESCE(contract_status, 'MISSING')
                    WHERE run_id = ? AND task_id = ? AND finished_at IS NULL
                    """,
                    (now, run_id, task_id),
                )
                affected_runs.add(run_id)
                recovered.append(
                    {
                        "run_id": run_id,
                        "task_id": task_id,
                        "previous_pid": pid,
                        "new_status": new_status,
                        "reason": reason,
                    }
                )

        for rid in affected_runs:
            self.unlock_ready_tasks(rid)

        return recovered
