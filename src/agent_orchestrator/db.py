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
    integration_branch TEXT,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    auto_review INTEGER NOT NULL DEFAULT 0,
    auto_rework INTEGER NOT NULL DEFAULT 0,
    auto_integrate INTEGER NOT NULL DEFAULT 0,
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
    reasoning_effort TEXT,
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
    requested_model TEXT,
    resolved_model TEXT,
    reasoning_effort TEXT,
    command_json TEXT,
    prompt_path TEXT,
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_sec REAL,
    exit_code INTEGER,
    termination_reason TEXT,
    contract_status TEXT,
    result_json TEXT,
    git_facts_json TEXT,
    scope_violations_json TEXT,
    token_usage_json TEXT,
    events_summary_json TEXT,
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
    reviewer_adapter TEXT,
    reviewer_model TEXT,
    summary TEXT,
    issues_json TEXT,
    tests_verified_json TEXT,
    log_path TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    task_id TEXT,
    level TEXT NOT NULL,
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS integrations (
    integration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    source_branch TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    pre_merge_sha TEXT,
    merged_sha TEXT,
    status TEXT NOT NULL,
    conflict_files_json TEXT,
    test_results_json TEXT,
    error_message TEXT,
    started_at REAL NOT NULL,
    finished_at REAL,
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


_RUN_MIGRATION_COLUMNS: dict[str, str] = {
    "integration_branch": "TEXT",
    "auto_review": "INTEGER NOT NULL DEFAULT 0",
    "auto_rework": "INTEGER NOT NULL DEFAULT 0",
    "auto_integrate": "INTEGER NOT NULL DEFAULT 0",
}

_TASK_MIGRATION_COLUMNS: dict[str, str] = {
    "reasoning_effort": "TEXT",
}

_ATTEMPT_MIGRATION_COLUMNS: dict[str, str] = {
    "requested_model": "TEXT",
    "resolved_model": "TEXT",
    "reasoning_effort": "TEXT",
    "command_json": "TEXT",
    "prompt_path": "TEXT",
    "duration_sec": "REAL",
    "termination_reason": "TEXT",
    "token_usage_json": "TEXT",
    "events_summary_json": "TEXT",
}

_REVIEW_MIGRATION_COLUMNS: dict[str, str] = {
    "reviewer_adapter": "TEXT",
    "reviewer_model": "TEXT",
    "summary": "TEXT",
    "issues_json": "TEXT",
    "tests_verified_json": "TEXT",
    "log_path": "TEXT",
}


class ProjectDB:
    """Thread-safe SQLite WAL state store isolated per project."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            self._migrate_schema(conn)

    def _migrate_table_columns(
        self, conn: sqlite3.Connection, table_name: str, columns: dict[str, str]
    ) -> None:
        existing = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for col_name, col_type in columns.items():
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        """Idempotently add V0.2+ columns to existing V0.1 SQLite DBs."""
        self._migrate_table_columns(conn, "runs", _RUN_MIGRATION_COLUMNS)
        self._migrate_table_columns(conn, "tasks", _TASK_MIGRATION_COLUMNS)
        self._migrate_table_columns(conn, "task_attempts", _ATTEMPT_MIGRATION_COLUMNS)
        self._migrate_table_columns(conn, "reviews", _REVIEW_MIGRATION_COLUMNS)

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
        auto_review: bool = False,
        auto_rework: bool = False,
        integration_branch: str | None = None,
        auto_integrate: bool = False,
    ) -> None:
        validate_dag(tasks)
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo_path, base_branch, integration_branch, goal, status,
                    auto_review, auto_rework, auto_integrate, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_path,
                    base_branch,
                    integration_branch,
                    goal,
                    RunStatus.ACTIVE.value,
                    1 if auto_review else 0,
                    1 if auto_rework else 0,
                    1 if auto_integrate else 0,
                    now,
                    now,
                ),
            )
            for task in tasks:
                deps = task.get("depends_on", [])
                initial_status = TaskStatus.READY.value if not deps else TaskStatus.PENDING.value
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, run_id, title, description, adapter, role, model, reasoning_effort,
                        status, scope_json, retry_count, max_retries, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        task["id"],
                        run_id,
                        task["title"],
                        task["description"],
                        task.get("adapter") or default_adapter,
                        task.get("role") or "worker",
                        task.get("model"),
                        task.get("reasoning_effort"),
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

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """List runs in this project ordered by most recently updated, with per-status counts."""
        with self._connect() as conn:
            run_rows = conn.execute(
                "SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
            runs: list[dict[str, Any]] = []
            for rr in run_rows:
                rdict = dict(rr)
                task_rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM tasks WHERE run_id = ? GROUP BY status",
                    (rdict["run_id"],),
                ).fetchall()
                counts: dict[str, int] = {"total": 0}
                for tr in task_rows:
                    counts[tr["status"]] = int(tr["cnt"])
                    counts["total"] += int(tr["cnt"])
                rdict["counts"] = counts
                runs.append(rdict)
        return runs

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
        requested_model: str | None = None,
        resolved_model: str | None = None,
        reasoning_effort: str | None = None,
        command_argv: list[str] | None = None,
        prompt_path: str | None = None,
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
                    run_id, task_id, attempt_no, adapter_name, adapter_version,
                    requested_model, resolved_model, reasoning_effort, command_json, prompt_path,
                    started_at, log_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    attempt_no,
                    adapter_name,
                    adapter_version,
                    requested_model,
                    resolved_model,
                    reasoning_effort,
                    json.dumps(command_argv, ensure_ascii=False) if command_argv is not None else None,
                    prompt_path,
                    now,
                    log_path,
                ),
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
        resolved_model: str | None = None,
        duration_sec: float | None = None,
        termination_reason: str | None = None,
        token_usage: dict[str, Any] | None = None,
        events_summary: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE task_attempts
                SET finished_at = ?, exit_code = ?, contract_status = ?,
                    result_json = ?, git_facts_json = ?, scope_violations_json = ?,
                    resolved_model = COALESCE(?, resolved_model),
                    duration_sec = ?, termination_reason = ?,
                    token_usage_json = ?, events_summary_json = ?
                WHERE run_id = ? AND task_id = ? AND attempt_no = ?
                """,
                (
                    time.time(),
                    exit_code,
                    contract_status,
                    json.dumps(result_json, ensure_ascii=False) if result_json is not None else None,
                    json.dumps(git_facts_json, ensure_ascii=False) if git_facts_json is not None else None,
                    json.dumps(scope_violations, ensure_ascii=False),
                    resolved_model,
                    duration_sec,
                    termination_reason,
                    json.dumps(token_usage, ensure_ascii=False) if token_usage is not None else None,
                    json.dumps(events_summary, ensure_ascii=False) if events_summary is not None else None,
                    run_id,
                    task_id,
                    attempt_no,
                ),
            )

    def _attempt_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["result"] = json.loads(d.pop("result_json")) if d.get("result_json") else None
        d.pop("result_json", None)
        d["git_facts"] = json.loads(d.pop("git_facts_json")) if d.get("git_facts_json") else None
        d.pop("git_facts_json", None)
        d["scope_violations"] = (
            json.loads(d.pop("scope_violations_json")) if d.get("scope_violations_json") else []
        )
        d.pop("scope_violations_json", None)
        d["command_argv"] = json.loads(d.pop("command_json")) if d.get("command_json") else []
        d.pop("command_json", None)
        d["token_usage"] = json.loads(d.pop("token_usage_json")) if d.get("token_usage_json") else None
        d.pop("token_usage_json", None)
        d["events_summary"] = (
            json.loads(d.pop("events_summary_json")) if d.get("events_summary_json") else []
        )
        d.pop("events_summary_json", None)
        return d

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
        return self._attempt_row_to_dict(row) if row else None

    def get_attempt(self, run_id: str, task_id: str, attempt_no: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM task_attempts
                WHERE run_id = ? AND task_id = ? AND attempt_no = ?
                """,
                (run_id, task_id, int(attempt_no)),
            ).fetchone()
        return self._attempt_row_to_dict(row) if row else None

    def list_attempts(self, run_id: str, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_attempts
                WHERE run_id = ? AND task_id = ?
                ORDER BY attempt_no DESC
                """,
                (run_id, task_id),
            ).fetchall()
        return [self._attempt_row_to_dict(r) for r in rows]

    def add_review(
        self,
        run_id: str,
        task_id: str,
        attempt_no: int,
        decision: str,
        feedback: str,
        reviewer_adapter: str | None = None,
        reviewer_model: str | None = None,
        summary: str | None = None,
        issues: list[dict[str, Any]] | None = None,
        tests_verified: list[dict[str, Any]] | None = None,
        log_path: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reviews (
                    run_id, task_id, attempt_no, decision, feedback,
                    reviewer_adapter, reviewer_model, summary,
                    issues_json, tests_verified_json, log_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    attempt_no,
                    decision,
                    feedback,
                    reviewer_adapter,
                    reviewer_model,
                    summary,
                    json.dumps(issues, ensure_ascii=False) if issues is not None else None,
                    json.dumps(tests_verified, ensure_ascii=False) if tests_verified is not None else None,
                    log_path,
                    time.time(),
                ),
            )

    def get_reviews(self, run_id: str, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reviews WHERE run_id = ? AND task_id = ? ORDER BY review_id ASC",
                (run_id, task_id),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["issues"] = json.loads(d.pop("issues_json")) if d.get("issues_json") else []
            d.pop("issues_json", None)
            d["tests_verified"] = (
                json.loads(d.pop("tests_verified_json")) if d.get("tests_verified_json") else []
            )
            d.pop("tests_verified_json", None)
            out.append(d)
        return out

    def add_notification(
        self,
        run_id: str,
        task_id: str | None,
        level: str,
        code: str,
        message: str,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO notifications (run_id, task_id, level, code, message, acknowledged, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (run_id, task_id, level, code, message, time.time()),
            )
            return int(cur.lastrowid or 0)

    def list_notifications(
        self, run_id: str | None = None, unacknowledged_only: bool = True
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if unacknowledged_only:
            clauses.append("acknowledged = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM notifications {where} ORDER BY notification_id DESC",
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["acknowledged"] = bool(d["acknowledged"])
            out.append(d)
        return out

    def ack_notification(self, notification_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE notifications SET acknowledged = 1 WHERE notification_id = ?",
                (int(notification_id),),
            )
            return cur.rowcount > 0

    def record_integration_start(
        self,
        run_id: str,
        task_id: str,
        attempt_no: int,
        source_branch: str,
        target_branch: str,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO integrations (
                    run_id, task_id, attempt_no, source_branch, target_branch,
                    status, started_at
                ) VALUES (?, ?, ?, ?, ?, 'INTEGRATING', ?)
                """,
                (run_id, task_id, int(attempt_no), source_branch, target_branch, time.time()),
            )
            return int(cur.lastrowid or 0)

    def record_integration_finish(
        self,
        integration_id: int,
        status: str,
        pre_merge_sha: str,
        merged_sha: str,
        conflict_files: list[str],
        test_results: list[dict[str, Any]],
        error_message: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE integrations
                SET status = ?, pre_merge_sha = ?, merged_sha = ?,
                    conflict_files_json = ?, test_results_json = ?,
                    error_message = ?, finished_at = ?
                WHERE integration_id = ?
                """,
                (
                    status,
                    pre_merge_sha,
                    merged_sha,
                    json.dumps(conflict_files, ensure_ascii=False),
                    json.dumps(test_results, ensure_ascii=False),
                    error_message,
                    time.time(),
                    int(integration_id),
                ),
            )

    def _integration_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["conflict_files"] = (
            json.loads(d.pop("conflict_files_json")) if d.get("conflict_files_json") else []
        )
        d.pop("conflict_files_json", None)
        d["test_results"] = (
            json.loads(d.pop("test_results_json")) if d.get("test_results_json") else []
        )
        d.pop("test_results_json", None)
        return d

    def list_integrations(self, run_id: str, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if task_id is not None:
                rows = conn.execute(
                    "SELECT * FROM integrations WHERE run_id = ? AND task_id = ? ORDER BY integration_id DESC",
                    (run_id, task_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM integrations WHERE run_id = ? ORDER BY integration_id DESC",
                    (run_id,),
                ).fetchall()
        return [self._integration_row_to_dict(r) for r in rows]

    def get_latest_integration(self, run_id: str, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM integrations
                WHERE run_id = ? AND task_id = ?
                ORDER BY integration_id DESC LIMIT 1
                """,
                (run_id, task_id),
            ).fetchone()
        return self._integration_row_to_dict(row) if row else None

    def unlock_ready_tasks(self, run_id: str) -> list[str]:
        """Recompute PENDING/BLOCKED tasks based on dependency statuses; return newly READY task IDs."""
        newly_ready: list[str] = []
        with self._connect() as conn:
            run_row = conn.execute("SELECT auto_integrate FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            require_merged = bool(run_row and run_row["auto_integrate"])
            done_statuses = (
                {TaskStatus.MERGED.value}
                if require_merged
                else {TaskStatus.APPROVED.value, TaskStatus.MERGED.value}
            )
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
                    elif all(ds in done_statuses for ds in dep_statuses):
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
        run = self.get_run(run_id)
        require_merged = bool(run and run.get("auto_integrate"))
        done_statuses = (
            {TaskStatus.MERGED.value}
            if require_merged
            else {TaskStatus.APPROVED.value, TaskStatus.MERGED.value}
        )
        statuses = {t["status"] for t in tasks}
        if all(s in done_statuses for s in statuses):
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
                if new_status == TaskStatus.NEEDS_HUMAN.value:
                    conn.execute(
                        """
                        INSERT INTO notifications (run_id, task_id, level, code, message, acknowledged, created_at)
                        VALUES (?, ?, 'error', ?, ?, 0, ?)
                        """,
                        (
                            run_id,
                            task_id,
                            reason,
                            f"Task '{task_id}' entered NEEDS_HUMAN after lease expiry/crash ({retry_count}/{max_retries} retries).",
                            now,
                        ),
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
