"""Core Orchestrator engine managing plans, state transitions, worker jobs, and reviews."""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from .adapters.registry import AdapterRegistry
from .config import (
    ensure_initialized,
    get_orchestrator_home,
    load_global_config,
    load_role_prompt,
    load_schema,
    project_runtime_dir,
)
from .contract import evaluate_contract
from .db import ProjectDB
from .models import ContractStatus, RunStatus, TaskExecutionContext, TaskStatus
from .scope import has_scope_conflict
from .windows_proc import is_pid_alive, kill_process_tree
from .worktree import (
    collect_git_facts,
    create_worktree,
    ensure_git_repo,
    get_current_branch,
    remove_worktree,
)


@dataclass
class _ActiveJob:
    run_id: str
    task_id: str
    thread: threading.Thread
    done_event: threading.Event
    cancel_event: threading.Event


class Orchestrator:
    """Deterministic orchestration state machine over SQLite WAL and Git worktrees."""

    def __init__(self, home: Path | None = None) -> None:
        self.home = ensure_initialized(home or get_orchestrator_home())
        self.global_config = load_global_config(self.home)
        self.registry = AdapterRegistry(self.home)
        self._jobs_lock = threading.Lock()
        self._active_jobs: dict[tuple[str, str, str], _ActiveJob] = {}
        self._mock_behaviors: dict[str, dict[str, Any]] = {}

    def set_mock_behavior(self, task_id: str, behavior: dict[str, Any]) -> None:
        """Configure mock behavior for a task ID (primarily for testing)."""
        self._mock_behaviors[task_id] = behavior

    def _project_key(self, repo_root: Path) -> str:
        return str(repo_root).lower()

    def _get_db(self, repo_path: str | Path) -> tuple[Path, Path, ProjectDB]:
        repo_root = ensure_git_repo(Path(repo_path))
        rt_dir = project_runtime_dir(self.home, repo_root)
        db = ProjectDB(rt_dir / "state.db")
        return repo_root, rt_dir, db

    def _active_keys_for_repo(self, repo_root: Path) -> set[tuple[str, str]]:
        pkey = self._project_key(repo_root)
        with self._jobs_lock:
            return {
                (rid, tid)
                for (pk, rid, tid), job in self._active_jobs.items()
                if pk == pkey and not job.done_event.is_set()
            }

    def preflight(self, adapter_name: str | None = None, force: bool = False) -> dict[str, Any]:
        target = adapter_name or str(self.global_config.get("default_adapter", "codex"))
        adapter = self.registry.get(target)
        res = adapter.preflight(force=force)
        return res.to_dict()

    def submit_plan(
        self,
        repo_path: str,
        goal: str,
        tasks: list[dict[str, Any]],
        base_branch: str | None = None,
    ) -> dict[str, Any]:
        repo_root, _, db = self._get_db(repo_path)
        plan_schema = load_schema(self.home, "task_plan.schema.json")
        jsonschema.validate(instance={"tasks": tasks}, schema=plan_schema)

        branch = base_branch or get_current_branch(repo_root)
        run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        default_adapter = str(self.global_config.get("default_adapter", "codex"))
        default_max_retries = int(self.global_config.get("max_retries", 2))

        db.create_run_with_tasks(
            run_id=run_id,
            repo_path=str(repo_root),
            base_branch=branch,
            goal=goal,
            tasks=tasks,
            default_adapter=default_adapter,
            default_max_retries=default_max_retries,
        )
        created_tasks = db.list_tasks(run_id)
        return {
            "run_id": run_id,
            "repo_path": str(repo_root),
            "base_branch": branch,
            "goal": goal,
            "tasks": [
                {
                    "id": t["task_id"],
                    "title": t["title"],
                    "status": t["status"],
                    "adapter": t["adapter"],
                    "scope": t["scope"],
                    "depends_on": t["depends_on"],
                }
                for t in created_tasks
            ],
        }

    def get_snapshot(self, repo_path: str, run_id: str | None = None) -> dict[str, Any]:
        repo_root, _, db = self._get_db(repo_path)
        recovered = db.recover_stale_runs(
            is_pid_alive, active_task_keys=self._active_keys_for_repo(repo_root)
        )
        run = db.get_run(run_id) if run_id else db.get_latest_run()
        if not run:
            return {
                "repo_path": str(repo_root),
                "run": None,
                "tasks": [],
                "recovered_stale_tasks": recovered,
            }

        tasks = db.list_tasks(run["run_id"])
        summary_tasks: list[dict[str, Any]] = []
        for t in tasks:
            latest_attempt = db.get_latest_attempt(run["run_id"], t["task_id"])
            reviews = db.get_reviews(run["run_id"], t["task_id"])
            summary_tasks.append(
                {
                    "id": t["task_id"],
                    "title": t["title"],
                    "status": t["status"],
                    "adapter": t["adapter"],
                    "scope": t["scope"],
                    "depends_on": t["depends_on"],
                    "retry_count": t["retry_count"],
                    "max_retries": t["max_retries"],
                    "worktree_path": t["worktree_path"],
                    "branch_name": t["branch_name"],
                    "last_error": t["last_error"],
                    "contract_status": latest_attempt["contract_status"] if latest_attempt else None,
                    "scope_violations": latest_attempt["scope_violations"] if latest_attempt else [],
                    "latest_feedback": reviews[-1]["feedback"] if reviews else None,
                }
            )

        return {
            "repo_path": str(repo_root),
            "run": {
                "run_id": run["run_id"],
                "base_branch": run["base_branch"],
                "goal": run["goal"],
                "status": run["status"],
            },
            "tasks": summary_tasks,
            "recovered_stale_tasks": recovered,
        }

    def _render_worker_prompt(
        self,
        run: dict[str, Any],
        task: dict[str, Any],
        reviews: list[dict[str, Any]],
        schema_path: Path,
        result_path: Path,
    ) -> str:
        role_md = load_role_prompt(self.home, task["role"])
        parts = [
            role_md.strip(),
            "",
            "## Task Assignment",
            f"- Run ID: `{run['run_id']}`",
            f"- Task ID: `{task['task_id']}`",
            f"- Title: {task['title']}",
            f"- Base Branch: `{run['base_branch']}`",
            f"- Declared Scope: `{json.dumps(task['scope'], ensure_ascii=False)}`",
            "",
            "### Description",
            task["description"].strip(),
        ]
        if reviews:
            parts.extend(["", "### Previous Review Feedback (Must Address)"])
            for rev in reviews[-3:]:
                parts.append(f"- Attempt {rev['attempt_no']} ({rev['decision']}): {rev['feedback']}")
        elif task.get("last_error"):
            parts.extend(["", f"### Previous Execution Error", str(task["last_error"])])

        parts.extend(
            [
                "",
                "## Output Contract",
                f"- Schema path: `{schema_path}`",
                f"- Output file path: `{result_path}`",
                "- Ensure your final message is valid JSON conforming strictly to the worker_result schema.",
            ]
        )
        return "\n".join(parts).strip() + "\n"

    def dispatch_task(
        self,
        repo_path: str,
        run_id: str,
        task_id: str | None = None,
        adapter_name: str | None = None,
        async_mode: bool = True,
    ) -> dict[str, Any]:
        repo_root, rt_dir, db = self._get_db(repo_path)
        db.recover_stale_runs(is_pid_alive, active_task_keys=self._active_keys_for_repo(repo_root))

        run = db.get_run(run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")

        all_tasks = db.list_tasks(run_id)
        running_tasks = [t for t in all_tasks if t["status"] == TaskStatus.RUNNING.value]
        max_conc = int(self.global_config.get("max_concurrency", 1))
        if len(running_tasks) >= max_conc:
            return {
                "dispatched": False,
                "reason": "CONCURRENCY_LIMIT_REACHED",
                "running_tasks": [t["task_id"] for t in running_tasks],
                "max_concurrency": max_conc,
            }

        if task_id is None:
            candidates = [
                t
                for t in all_tasks
                if t["status"] == TaskStatus.READY.value
                and not any(has_scope_conflict(t["scope"], r["scope"]) for r in running_tasks)
            ]
            if not candidates:
                return {
                    "dispatched": False,
                    "reason": "NO_ELIGIBLE_READY_TASK",
                    "running_tasks": [t["task_id"] for t in running_tasks],
                }
            task = candidates[0]
        else:
            task = db.get_task(run_id, task_id)
            if not task:
                raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")
            if task["status"] not in {TaskStatus.READY.value, TaskStatus.FAILED.value}:
                return {
                    "dispatched": False,
                    "reason": f"TASK_NOT_DISPATCHABLE_IN_STATUS_{task['status']}",
                    "status": task["status"],
                }
            if task["status"] == TaskStatus.FAILED.value and task["retry_count"] > task["max_retries"]:
                db.update_task_fields(run_id, task["task_id"], status=TaskStatus.NEEDS_HUMAN.value)
                return {
                    "dispatched": False,
                    "reason": "MAX_RETRIES_EXCEEDED",
                    "status": TaskStatus.NEEDS_HUMAN.value,
                }
            for r in running_tasks:
                if has_scope_conflict(task["scope"], r["scope"]):
                    return {
                        "dispatched": False,
                        "reason": "SCOPE_CONFLICT",
                        "conflicting_task_id": r["task_id"],
                    }

        chosen_adapter = adapter_name or task["adapter"]
        adapter = self.registry.get(chosen_adapter)
        pf = adapter.preflight(force=False)
        if not pf.ok:
            return {
                "dispatched": False,
                "reason": pf.status,
                "preflight": pf.to_dict(),
            }

        wt_path = rt_dir / "wt" / task["task_id"]
        branch_name = create_worktree(
            repo_path=repo_root,
            base_branch=run["base_branch"],
            run_id=run_id,
            task_id=task["task_id"],
            worktree_path=wt_path,
        )

        orch_dir = wt_path / ".orchestrator"
        schema_path = orch_dir / "worker_result.schema.json"
        schema_obj = load_schema(self.home, "worker_result.schema.json")
        schema_path.write_text(json.dumps(schema_obj, indent=2), encoding="utf-8")
        result_path = orch_dir / "result.json"
        if result_path.exists():
            result_path.unlink()

        reviews = db.get_reviews(run_id, task["task_id"])
        prompt = self._render_worker_prompt(run, task, reviews, schema_path, result_path)

        attempt_no = db.record_attempt_start(
            run_id=run_id,
            task_id=task["task_id"],
            adapter_name=chosen_adapter,
            adapter_version=pf.version,
            log_path="",
        )
        log_path = self.home / "runtime" / "logs" / run_id / f"{task['task_id']}-attempt-{attempt_no}.log"
        with db._connect() as conn:  # update exact log path on attempt row
            conn.execute(
                "UPDATE task_attempts SET log_path = ? WHERE run_id = ? AND task_id = ? AND attempt_no = ?",
                (str(log_path), run_id, task["task_id"], attempt_no),
            )

        lease_ttl = int(self.global_config.get("lease_ttl_sec", 1500))
        db.update_task_fields(
            run_id,
            task["task_id"],
            status=TaskStatus.RUNNING.value,
            adapter=chosen_adapter,
            worktree_path=str(wt_path),
            branch_name=branch_name,
            worker_pid=None,
            lease_expires_at=time.time() + lease_ttl,
            last_error=None,
        )

        cancel_event = threading.Event()
        done_event = threading.Event()
        job_key = (self._project_key(repo_root), run_id, task["task_id"])

        def _on_pid(pid: int) -> None:
            db.update_task_fields(run_id, task["task_id"], worker_pid=pid)

        ctx = TaskExecutionContext(
            run_id=run_id,
            task_id=task["task_id"],
            worktree_path=wt_path,
            prompt=prompt,
            schema_path=schema_path,
            result_path=result_path,
            log_path=log_path,
            model=task.get("model"),
            wall_timeout_sec=int(self.global_config.get("wall_timeout_sec", 1200)),
            idle_timeout_sec=int(self.global_config.get("idle_timeout_sec", 300)),
            on_pid=_on_pid,
            cancel_event=cancel_event,
            mock_behavior=self._mock_behaviors.get(task["task_id"], {}),
        )

        def _worker_runner() -> None:
            try:
                raw_out = adapter.run(ctx)
                max_diff_chars = int(self.global_config.get("max_diff_chars", 24000))
                git_facts, _ = collect_git_facts(
                    wt_path, run["base_branch"], task["scope"], max_diff_chars=max_diff_chars
                )
                report = evaluate_contract(raw_out, git_facts, result_path, schema_obj)

                db.record_attempt_finish(
                    run_id=run_id,
                    task_id=task["task_id"],
                    attempt_no=attempt_no,
                    exit_code=raw_out.process_result.exit_code,
                    contract_status=report.status.value,
                    result_json=report.result,
                    git_facts_json=git_facts.to_dict(),
                    scope_violations=git_facts.scope_violations,
                )

                if report.status in {ContractStatus.VALID, ContractStatus.PARTIAL_CONTRACT}:
                    db.update_task_fields(
                        run_id,
                        task["task_id"],
                        status=TaskStatus.REVIEW.value,
                        worker_pid=None,
                        lease_expires_at=None,
                        last_error=None,
                    )
                else:
                    cur_task = db.get_task(run_id, task["task_id"])
                    cur_retries = int(cur_task["retry_count"]) if cur_task else int(task["retry_count"])
                    max_ret = int(cur_task["max_retries"]) if cur_task else int(task["max_retries"])
                    reason = (
                        f"termination={raw_out.process_result.termination_reason}, "
                        f"exit_code={raw_out.process_result.exit_code}; "
                        + "; ".join(report.errors)
                    )
                    if cur_retries >= max_ret:
                        db.update_task_fields(
                            run_id,
                            task["task_id"],
                            status=TaskStatus.NEEDS_HUMAN.value,
                            worker_pid=None,
                            lease_expires_at=None,
                            last_error=reason,
                        )
                    else:
                        db.update_task_fields(
                            run_id,
                            task["task_id"],
                            status=TaskStatus.FAILED.value,
                            retry_count=cur_retries + 1,
                            worker_pid=None,
                            lease_expires_at=None,
                            last_error=reason,
                        )
                db.unlock_ready_tasks(run_id)
            except Exception as exc:  # noqa: BLE001
                db.record_attempt_finish(
                    run_id=run_id,
                    task_id=task["task_id"],
                    attempt_no=attempt_no,
                    exit_code=-1,
                    contract_status=ContractStatus.MISSING.value,
                    result_json=None,
                    git_facts_json=None,
                    scope_violations=[],
                )
                cur_task = db.get_task(run_id, task["task_id"])
                cur_retries = int(cur_task["retry_count"]) if cur_task else 0
                max_ret = int(cur_task["max_retries"]) if cur_task else 2
                next_status = (
                    TaskStatus.NEEDS_HUMAN.value if cur_retries >= max_ret else TaskStatus.FAILED.value
                )
                new_retry = cur_retries if next_status == TaskStatus.NEEDS_HUMAN.value else cur_retries + 1
                db.update_task_fields(
                    run_id,
                    task["task_id"],
                    status=next_status,
                    retry_count=new_retry,
                    worker_pid=None,
                    lease_expires_at=None,
                    last_error=str(exc),
                )
                db.unlock_ready_tasks(run_id)
            finally:
                done_event.set()
                with self._jobs_lock:
                    self._active_jobs.pop(job_key, None)

        thread = threading.Thread(
            target=_worker_runner,
            name=f"orch-{run_id}-{task['task_id']}",
            daemon=True,
        )
        job = _ActiveJob(
            run_id=run_id,
            task_id=task["task_id"],
            thread=thread,
            done_event=done_event,
            cancel_event=cancel_event,
        )
        with self._jobs_lock:
            self._active_jobs[job_key] = job

        thread.start()
        if not async_mode:
            thread.join()
            updated = db.get_task(run_id, task["task_id"])
            return {
                "dispatched": True,
                "run_id": run_id,
                "task_id": task["task_id"],
                "attempt_no": attempt_no,
                "status": updated["status"] if updated else TaskStatus.FAILED.value,
                "worktree_path": str(wt_path),
                "branch_name": branch_name,
            }

        return {
            "dispatched": True,
            "run_id": run_id,
            "task_id": task["task_id"],
            "attempt_no": attempt_no,
            "status": TaskStatus.RUNNING.value,
            "worktree_path": str(wt_path),
            "branch_name": branch_name,
        }

    def wait_task(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        timeout_sec: int = 30,
    ) -> dict[str, Any]:
        repo_root, _, db = self._get_db(repo_path)
        clamped = max(1, min(int(timeout_sec), 60))
        job_key = (self._project_key(repo_root), run_id, task_id)
        with self._jobs_lock:
            job = self._active_jobs.get(job_key)

        if job is not None:
            finished = job.done_event.wait(timeout=clamped)
        else:
            finished = True

        db.recover_stale_runs(is_pid_alive, active_task_keys=self._active_keys_for_repo(repo_root))
        task = db.get_task(run_id, task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")
        attempt = db.get_latest_attempt(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "completed_wait": finished,
            "status": task["status"],
            "retry_count": task["retry_count"],
            "max_retries": task["max_retries"],
            "last_error": task["last_error"],
            "contract_status": attempt["contract_status"] if attempt else None,
            "scope_violations": attempt["scope_violations"] if attempt else [],
        }

    def get_task_review(self, repo_path: str, run_id: str, task_id: str) -> dict[str, Any]:
        _, _, db = self._get_db(repo_path)
        run = db.get_run(run_id)
        task = db.get_task(run_id, task_id)
        if not run or not task:
            raise ValueError(f"Run '{run_id}' or task '{task_id}' not found")

        attempt = db.get_latest_attempt(run_id, task_id)
        wt_path = Path(task["worktree_path"]) if task.get("worktree_path") else None
        diff_text = ""
        git_facts_dict = attempt["git_facts"] if attempt else None
        scope_violations = attempt["scope_violations"] if attempt else []

        if wt_path and wt_path.exists():
            max_diff_chars = int(self.global_config.get("max_diff_chars", 24000))
            facts, diff_text = collect_git_facts(
                wt_path, run["base_branch"], task["scope"], max_diff_chars=max_diff_chars
            )
            git_facts_dict = facts.to_dict()
            scope_violations = facts.scope_violations

        log_tail = ""
        if attempt and attempt.get("log_path"):
            lp = Path(attempt["log_path"])
            if lp.is_file():
                lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                log_tail = "\n".join(lines[-60:])

        return {
            "run_id": run_id,
            "task_id": task_id,
            "title": task["title"],
            "status": task["status"],
            "declared_scope": task["scope"],
            "worktree_path": task["worktree_path"],
            "branch_name": task["branch_name"],
            "attempt_no": attempt["attempt_no"] if attempt else 0,
            "contract_status": attempt["contract_status"] if attempt else None,
            "worker_result": attempt["result"] if attempt else None,
            "git_facts": git_facts_dict,
            "scope_violations": scope_violations,
            "diff": diff_text,
            "log_tail": log_tail,
            "reviews": db.get_reviews(run_id, task_id),
        }

    def submit_review(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        decision: str,
        feedback: str = "",
    ) -> dict[str, Any]:
        _, _, db = self._get_db(repo_path)
        task = db.get_task(run_id, task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")
        attempt = db.get_latest_attempt(run_id, task_id)
        attempt_no = int(attempt["attempt_no"]) if attempt else 0

        normalized = decision.strip().lower()
        if normalized not in {"approve", "request_changes"}:
            raise ValueError("decision must be 'approve' or 'request_changes'")

        db.add_review(run_id, task_id, attempt_no, normalized, feedback)

        if normalized == "approve":
            db.update_task_fields(run_id, task_id, status=TaskStatus.APPROVED.value, last_error=None)
            newly_ready = db.unlock_ready_tasks(run_id)
            run = db.get_run(run_id)
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": TaskStatus.APPROVED.value,
                "newly_ready_tasks": newly_ready,
                "run_status": run["status"] if run else RunStatus.ACTIVE.value,
            }

        # request_changes -> rework or circuit break to NEEDS_HUMAN
        cur_retries = int(task["retry_count"])
        max_ret = int(task["max_retries"])
        if cur_retries >= max_ret:
            db.update_task_fields(
                run_id,
                task_id,
                status=TaskStatus.NEEDS_HUMAN.value,
                last_error=f"Max retries ({max_ret}) reached after review feedback: {feedback}",
            )
            db.unlock_ready_tasks(run_id)
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": TaskStatus.NEEDS_HUMAN.value,
                "retry_count": cur_retries,
                "max_retries": max_ret,
                "circuit_breaker_triggered": True,
            }

        new_retry = cur_retries + 1
        db.update_task_fields(
            run_id,
            task_id,
            status=TaskStatus.READY.value,
            retry_count=new_retry,
            last_error=feedback or "Changes requested in review",
        )
        db.unlock_ready_tasks(run_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "status": TaskStatus.READY.value,
            "retry_count": new_retry,
            "max_retries": max_ret,
            "circuit_breaker_triggered": False,
        }

    def cancel_or_cleanup(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        action: str,
        delete_branch: bool = False,
    ) -> dict[str, Any]:
        repo_root, _, db = self._get_db(repo_path)
        task = db.get_task(run_id, task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")

        act = action.strip().lower()
        if act not in {"cancel", "cleanup"}:
            raise ValueError("action must be 'cancel' or 'cleanup'")

        job_key = (self._project_key(repo_root), run_id, task_id)
        with self._jobs_lock:
            job = self._active_jobs.get(job_key)

        if act == "cancel":
            if job is not None:
                job.cancel_event.set()
            if task.get("worker_pid"):
                kill_process_tree(int(task["worker_pid"]))
            if job is not None:
                job.done_event.wait(timeout=10)
            db.update_task_fields(
                run_id,
                task_id,
                status=TaskStatus.FAILED.value,
                worker_pid=None,
                lease_expires_at=None,
                last_error="Cancelled by user/manager",
            )
            db.unlock_ready_tasks(run_id)
            return {"run_id": run_id, "task_id": task_id, "action": "cancel", "status": TaskStatus.FAILED.value}

        # cleanup
        if task["status"] == TaskStatus.RUNNING.value or (job is not None and not job.done_event.is_set()):
            raise RuntimeError("Cannot cleanup worktree while task is RUNNING; cancel it first.")

        wt_str = task.get("worktree_path")
        branch_name = task.get("branch_name")
        if wt_str:
            remove_worktree(
                repo_root,
                Path(wt_str),
                branch_name=branch_name,
                delete_branch=delete_branch,
            )
        db.update_task_fields(
            run_id,
            task_id,
            worktree_path=None,
            branch_name=None if delete_branch else branch_name,
        )
        return {
            "run_id": run_id,
            "task_id": task_id,
            "action": "cleanup",
            "removed_worktree": wt_str,
            "deleted_branch": delete_branch,
        }
