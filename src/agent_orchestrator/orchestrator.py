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
    load_adapter_config,
    load_global_config,
    load_role_prompt,
    load_schema,
    project_runtime_dir,
    save_global_config,
)
from .contract import evaluate_contract
from .db import ProjectDB
from .event_parser import parse_attempt_log, resolve_codex_defaults
from .integration import (
    collect_delivery_summary,
    ensure_integration_branch,
    load_integration_test_commands,
    run_integration_merge,
    snapshot_dirty_worktree,
)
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
        self._state_cond = threading.Condition(self._jobs_lock)
        self._dispatch_lock = threading.RLock()
        self._integration_lock = threading.Lock()
        self._active_jobs: dict[tuple[str, str, str], _ActiveJob] = {}
        self._active_reviews: dict[tuple[str, str, str], _ActiveJob] = {}
        self._active_integrations: dict[tuple[str, str, str], _ActiveJob] = {}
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

    def _active_review_ids_for_run(self, repo_root: Path, run_id: str) -> list[str]:
        pkey = self._project_key(repo_root)
        with self._jobs_lock:
            return sorted(
                tid
                for (pk, rid, tid), job in self._active_reviews.items()
                if pk == pkey and rid == run_id and not job.done_event.is_set()
            )

    def _active_integration_ids_for_run(self, repo_root: Path, run_id: str) -> list[str]:
        pkey = self._project_key(repo_root)
        with self._jobs_lock:
            return sorted(
                tid
                for (pk, rid, tid), job in self._active_integrations.items()
                if pk == pkey and rid == run_id and not job.done_event.is_set()
            )

    def _emit_needs_human_notification(
        self, db: ProjectDB, run_id: str, task_id: str, code: str, message: str
    ) -> int:
        return db.add_notification(
            run_id=run_id,
            task_id=task_id,
            level="error",
            code=code,
            message=message,
        )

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
        auto_review: bool | None = None,
        auto_rework: bool | None = None,
        auto_integrate: bool | None = None,
    ) -> dict[str, Any]:
        repo_root, _, db = self._get_db(repo_path)
        plan_schema = load_schema(self.home, "task_plan.schema.json")
        jsonschema.validate(instance={"tasks": tasks}, schema=plan_schema)

        branch = base_branch or get_current_branch(repo_root)
        run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        integration_branch = ensure_integration_branch(
            repo_root, branch, f"orch/{run_id}/integration"
        )
        default_adapter = str(self.global_config.get("default_adapter", "codex"))
        default_max_retries = int(self.global_config.get("max_retries", 2))
        eff_auto_review = (
            bool(auto_review)
            if auto_review is not None
            else bool(self.global_config.get("auto_review", False))
        )
        eff_auto_rework = (
            bool(auto_rework)
            if auto_rework is not None
            else bool(self.global_config.get("auto_rework", False))
        )
        eff_auto_integrate = (
            bool(auto_integrate)
            if auto_integrate is not None
            else bool(self.global_config.get("auto_integrate", False))
        )

        db.create_run_with_tasks(
            run_id=run_id,
            repo_path=str(repo_root),
            base_branch=branch,
            goal=goal,
            tasks=tasks,
            default_adapter=default_adapter,
            default_max_retries=default_max_retries,
            auto_review=eff_auto_review,
            auto_rework=eff_auto_rework,
            integration_branch=integration_branch,
            auto_integrate=eff_auto_integrate,
        )
        created_tasks = db.list_tasks(run_id)
        return {
            "run_id": run_id,
            "repo_path": str(repo_root),
            "base_branch": branch,
            "integration_branch": integration_branch,
            "goal": goal,
            "auto_review": eff_auto_review,
            "auto_rework": eff_auto_rework,
            "auto_integrate": eff_auto_integrate,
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
        active_reviews = set(self._active_review_ids_for_run(repo_root, run["run_id"]))
        active_integrations = set(self._active_integration_ids_for_run(repo_root, run["run_id"]))
        codex_defaults = resolve_codex_defaults()
        cfg_default_model = self.global_config.get("default_model")
        cfg_default_effort = self.global_config.get("default_reasoning_effort")
        summary_tasks: list[dict[str, Any]] = []
        now_ts = time.time()
        for t in tasks:
            latest_attempt = db.get_latest_attempt(run["run_id"], t["task_id"])
            reviews = db.get_reviews(run["run_id"], t["task_id"])

            eff_req_model = t.get("model") or cfg_default_model
            eff_req_effort = t.get("reasoning_effort") or cfg_default_effort
            resolved_model = ""
            resolved_effort = ""
            duration_sec: float | None = None
            last_progress = ""
            token_usage = None
            command_argv: list[str] = []
            termination_reason: str | None = None
            adapter_version = ""
            attempt_no = 0
            started_at: float | None = None
            finished_at: float | None = None
            prompt_path: str | None = None
            log_path: str | None = None

            if latest_attempt:
                attempt_no = int(latest_attempt["attempt_no"])
                adapter_version = str(latest_attempt.get("adapter_version") or "")
                resolved_model = str(latest_attempt.get("resolved_model") or "")
                resolved_effort = str(latest_attempt.get("reasoning_effort") or "")
                command_argv = latest_attempt.get("command_argv") or []
                termination_reason = latest_attempt.get("termination_reason")
                token_usage = latest_attempt.get("token_usage")
                started_at = latest_attempt.get("started_at")
                finished_at = latest_attempt.get("finished_at")
                prompt_path = latest_attempt.get("prompt_path")
                log_path = latest_attempt.get("log_path")

                if t["status"] == TaskStatus.RUNNING.value and started_at is not None:
                    duration_sec = round(max(0.0, now_ts - float(started_at)), 1)
                    lp = Path(log_path) if log_path else None
                    live_parsed = parse_attempt_log(
                        lp,
                        str(latest_attempt.get("adapter_name") or t["adapter"]),
                        requested_model=latest_attempt.get("requested_model") or eff_req_model,
                    )
                    if not resolved_model or resolved_model.startswith("default"):
                        resolved_model = str(live_parsed.get("resolved_model") or resolved_model)
                    last_progress = str(live_parsed.get("last_progress") or "")
                    if live_parsed.get("token_usage"):
                        token_usage = live_parsed["token_usage"]
                else:
                    duration_sec = latest_attempt.get("duration_sec")
                    events = latest_attempt.get("events_summary") or []
                    if events:
                        last_progress = str(events[-1].get("summary") or "")
            else:
                resolved_model = str(
                    parse_attempt_log(
                        None, t["adapter"], requested_model=eff_req_model
                    ).get("resolved_model")
                    or ""
                )

            if not resolved_effort:
                if eff_req_effort:
                    resolved_effort = str(eff_req_effort)
                elif t["adapter"] == "codex" and codex_defaults.get("reasoning_effort"):
                    resolved_effort = f"{codex_defaults['reasoning_effort']} (默认)"
                else:
                    resolved_effort = "默认"

            summary_tasks.append(
                {
                    "id": t["task_id"],
                    "title": t["title"],
                    "description": t["description"],
                    "status": t["status"],
                    "adapter": t["adapter"],
                    "adapter_version": adapter_version,
                    "role": t["role"],
                    "model": t.get("model"),
                    "resolved_model": resolved_model,
                    "reasoning_effort": t.get("reasoning_effort"),
                    "resolved_reasoning_effort": resolved_effort,
                    "scope": t["scope"],
                    "depends_on": t["depends_on"],
                    "retry_count": t["retry_count"],
                    "max_retries": t["max_retries"],
                    "worktree_path": t["worktree_path"],
                    "branch_name": t["branch_name"],
                    "worker_pid": t.get("worker_pid"),
                    "last_error": t["last_error"],
                    "attempt_no": attempt_no,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "duration_sec": duration_sec,
                    "termination_reason": termination_reason,
                    "command_argv": command_argv,
                    "token_usage": token_usage,
                    "last_progress": last_progress,
                    "prompt_path": prompt_path,
                    "log_path": log_path,
                    "contract_status": latest_attempt["contract_status"] if latest_attempt else None,
                    "scope_violations": latest_attempt["scope_violations"] if latest_attempt else [],
                    "latest_feedback": reviews[-1]["feedback"] if reviews else None,
                    "latest_review": reviews[-1] if reviews else None,
                    "latest_integration": db.get_latest_integration(run["run_id"], t["task_id"]),
                    "is_reviewing": t["task_id"] in active_reviews,
                    "is_integrating": t["task_id"] in active_integrations,
                }
            )

        delivery_summary = None
        if (
            run["status"] == RunStatus.COMPLETED.value
            and run.get("integration_branch")
            and any(t["status"] == TaskStatus.MERGED.value for t in summary_tasks)
        ):
            delivery_summary = collect_delivery_summary(
                repo_root, run["base_branch"], str(run["integration_branch"])
            )

        return {
            "repo_path": str(repo_root),
            "max_concurrency": int(self.global_config.get("max_concurrency", 2)),
            "active_reviews": sorted(active_reviews),
            "active_integrations": sorted(active_integrations),
            "notifications": db.list_notifications(run["run_id"], unacknowledged_only=True),
            "delivery_summary": delivery_summary,
            "run": {
                "run_id": run["run_id"],
                "base_branch": run["base_branch"],
                "integration_branch": run.get("integration_branch"),
                "goal": run["goal"],
                "status": run["status"],
                "auto_review": bool(run.get("auto_review", 0)),
                "auto_rework": bool(run.get("auto_rework", 0)),
                "auto_integrate": bool(run.get("auto_integrate", 0)),
                "created_at": run["created_at"],
                "updated_at": run["updated_at"],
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
        with self._dispatch_lock:
            repo_root, rt_dir, db = self._get_db(repo_path)
            db.recover_stale_runs(is_pid_alive, active_task_keys=self._active_keys_for_repo(repo_root))

            run = db.get_run(run_id)
            if not run:
                raise ValueError(f"Run '{run_id}' not found")

            all_tasks = db.list_tasks(run_id)
            running_tasks = [t for t in all_tasks if t["status"] == TaskStatus.RUNNING.value]
            max_conc = int(self.global_config.get("max_concurrency", 2))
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
                    self._emit_needs_human_notification(
                        db,
                        run_id,
                        task["task_id"],
                        "MAX_RETRIES_EXCEEDED",
                        f"Task '{task['task_id']}' exceeded max_retries ({task['max_retries']}).",
                    )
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
            int_branch = run.get("integration_branch")
            base_ref = (
                ensure_integration_branch(repo_root, run["base_branch"], str(int_branch))
                if int_branch
                else run["base_branch"]
            )
            latest_int = db.get_latest_integration(run_id, task["task_id"])
            reset_branch = bool(latest_int and latest_int.get("status") == "CONFLICT")
            branch_name = create_worktree(
                repo_path=repo_root,
                base_branch=base_ref,
                run_id=run_id,
                task_id=task["task_id"],
                worktree_path=wt_path,
                reset_branch=reset_branch,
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

            eff_model = task.get("model") or self.global_config.get("default_model")
            eff_model_str = str(eff_model) if eff_model else None
            eff_reasoning = task.get("reasoning_effort") or self.global_config.get("default_reasoning_effort")
            eff_reasoning_str = str(eff_reasoning) if eff_reasoning else None

            initial_resolved_model = str(
                parse_attempt_log(None, chosen_adapter, requested_model=eff_model_str).get(
                    "resolved_model"
                )
                or ""
            )
            attempt_no = db.record_attempt_start(
                run_id=run_id,
                task_id=task["task_id"],
                adapter_name=chosen_adapter,
                adapter_version=pf.version,
                log_path="",
                requested_model=eff_model_str,
                resolved_model=initial_resolved_model,
                reasoning_effort=eff_reasoning_str,
            )
            run_log_dir = self.home / "runtime" / "logs" / run_id
            run_log_dir.mkdir(parents=True, exist_ok=True)
            log_path = run_log_dir / f"{task['task_id']}-attempt-{attempt_no}.log"
            prompt_archive_path = run_log_dir / f"{task['task_id']}-attempt-{attempt_no}.prompt.md"
            prompt_archive_path.write_text(prompt, encoding="utf-8")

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
                model=eff_model_str,
                reasoning_effort=eff_reasoning_str,
                wall_timeout_sec=int(self.global_config.get("wall_timeout_sec", 1200)),
                idle_timeout_sec=int(self.global_config.get("idle_timeout_sec", 300)),
                on_pid=_on_pid,
                cancel_event=cancel_event,
                mock_behavior=self._mock_behaviors.get(task["task_id"], {}),
            )

            initial_cmd: list[str] = []
            if hasattr(adapter, "build_command"):
                try:
                    initial_cmd = list(adapter.build_command(ctx))
                except Exception:  # noqa: BLE001
                    initial_cmd = []

            with db._connect() as conn:
                conn.execute(
                    """
                    UPDATE task_attempts
                    SET log_path = ?, prompt_path = ?, command_json = ?
                    WHERE run_id = ? AND task_id = ? AND attempt_no = ?
                    """,
                    (
                        str(log_path),
                        str(prompt_archive_path),
                        json.dumps(initial_cmd, ensure_ascii=False) if initial_cmd else None,
                        run_id,
                        task["task_id"],
                        attempt_no,
                    ),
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

            def _worker_runner() -> None:
                runner_start = time.monotonic()
                try:
                    raw_out = adapter.run(ctx)
                    max_diff_chars = int(self.global_config.get("max_diff_chars", 24000))
                    git_facts, _ = collect_git_facts(
                        wt_path, base_ref, task["scope"], max_diff_chars=max_diff_chars
                    )
                    report = evaluate_contract(raw_out, git_facts, result_path, schema_obj)
                    parsed_log = parse_attempt_log(
                        log_path, chosen_adapter, requested_model=task.get("model")
                    )
                    final_resolved_model = raw_out.resolved_model or str(
                        parsed_log.get("resolved_model") or initial_resolved_model
                    )
                    if raw_out.command_argv:
                        with db._connect() as conn:
                            conn.execute(
                                "UPDATE task_attempts SET command_json = ? WHERE run_id = ? AND task_id = ? AND attempt_no = ?",
                                (
                                    json.dumps(raw_out.command_argv, ensure_ascii=False),
                                    run_id,
                                    task["task_id"],
                                    attempt_no,
                                ),
                            )

                    db.record_attempt_finish(
                        run_id=run_id,
                        task_id=task["task_id"],
                        attempt_no=attempt_no,
                        exit_code=raw_out.process_result.exit_code,
                        contract_status=report.status.value,
                        result_json=report.result,
                        git_facts_json=git_facts.to_dict(),
                        scope_violations=git_facts.scope_violations,
                        resolved_model=final_resolved_model,
                        duration_sec=raw_out.process_result.duration_sec,
                        termination_reason=raw_out.process_result.termination_reason,
                        token_usage=parsed_log.get("token_usage"),
                        events_summary=parsed_log.get("events_summary"),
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
                        db.unlock_ready_tasks(run_id)
                        cur_run = db.get_run(run_id)
                        if cur_run and cur_run.get("auto_review"):
                            try:
                                self.run_review(
                                    repo_path=str(repo_root),
                                    run_id=run_id,
                                    task_id=task["task_id"],
                                    auto_apply=True,
                                    auto_rework=bool(cur_run.get("auto_rework")),
                                    async_mode=True,
                                )
                            except Exception as rev_exc:  # noqa: BLE001
                                db.update_task_fields(
                                    run_id,
                                    task["task_id"],
                                    last_error=f"Auto-review dispatch failed: {rev_exc}",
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
                            self._emit_needs_human_notification(
                                db,
                                run_id,
                                task["task_id"],
                                "EXECUTION_MAX_RETRIES",
                                f"Task '{task['task_id']}' failed after {cur_retries}/{max_ret} retries: {reason}",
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
                        duration_sec=round(time.monotonic() - runner_start, 3),
                        termination_reason="exception",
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
                    if next_status == TaskStatus.NEEDS_HUMAN.value:
                        self._emit_needs_human_notification(
                            db,
                            run_id,
                            task["task_id"],
                            "WORKER_EXCEPTION_MAX_RETRIES",
                            f"Task '{task['task_id']}' raised exception after {cur_retries}/{max_ret} retries: {exc}",
                        )
                    db.unlock_ready_tasks(run_id)
                finally:
                    with self._jobs_lock:
                        done_event.set()
                        self._active_jobs.pop(job_key, None)
                        self._state_cond.notify_all()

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
        deadline = time.monotonic() + clamped
        job_key = (self._project_key(repo_root), run_id, task_id)
        with self._jobs_lock:
            job = self._active_jobs.get(job_key)

        finished = True
        if job is not None:
            finished = job.done_event.wait(timeout=clamped)

        # If auto_review or auto_integrate started downstream jobs right as the worker finished, wait for them too.
        while finished:
            with self._jobs_lock:
                follow_job = self._active_reviews.get(job_key) or self._active_integrations.get(job_key)
            if follow_job is None:
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                finished = False
                break
            finished = follow_job.done_event.wait(timeout=rem)
            if not finished:
                break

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

    def dispatch_ready(
        self,
        repo_path: str,
        run_id: str,
        max_to_dispatch: int | None = None,
        adapter_name: str | None = None,
        async_mode: bool = True,
    ) -> dict[str, Any]:
        """Dispatch all non-conflicting READY tasks concurrently up to max_concurrency."""
        with self._dispatch_lock:
            repo_root, _, db = self._get_db(repo_path)
            db.recover_stale_runs(is_pid_alive, active_task_keys=self._active_keys_for_repo(repo_root))
            run = db.get_run(run_id)
            if not run:
                raise ValueError(f"Run '{run_id}' not found")

            all_tasks = db.list_tasks(run_id)
            running_tasks = [t for t in all_tasks if t["status"] == TaskStatus.RUNNING.value]
            ready_tasks = [t for t in all_tasks if t["status"] == TaskStatus.READY.value]
            max_conc = int(self.global_config.get("max_concurrency", 2))
            available_slots = max(0, max_conc - len(running_tasks))
            if max_to_dispatch is not None:
                available_slots = min(available_slots, max(0, int(max_to_dispatch)))

            active_scope_holders = list(running_tasks)
            dispatched_tasks: list[dict[str, Any]] = []
            deferred_scope: list[dict[str, str]] = []
            deferred_conc: list[str] = []

            for t in ready_tasks:
                conflict_with = next(
                    (h["task_id"] for h in active_scope_holders if has_scope_conflict(t["scope"], h["scope"])),
                    None,
                )
                if conflict_with is not None:
                    deferred_scope.append({"task_id": t["task_id"], "conflicts_with": conflict_with})
                    continue

                if len(dispatched_tasks) >= available_slots:
                    deferred_conc.append(t["task_id"])
                    continue

                res = self.dispatch_task(
                    repo_path=str(repo_root),
                    run_id=run_id,
                    task_id=t["task_id"],
                    adapter_name=adapter_name,
                    async_mode=async_mode,
                )
                if res.get("dispatched"):
                    dispatched_tasks.append(res)
                    if async_mode:
                        active_scope_holders.append(t)
                else:
                    deferred_conc.append(t["task_id"])

            return {
                "run_id": run_id,
                "max_concurrency": max_conc,
                "dispatched_tasks": dispatched_tasks,
                "deferred_due_to_scope_conflict": deferred_scope,
                "deferred_due_to_concurrency": deferred_conc,
            }

    def wait_any(
        self,
        repo_path: str,
        run_id: str,
        timeout_sec: int = 30,
    ) -> dict[str, Any]:
        """Wait until any active worker or reviewer job in run_id finishes (or timeout expires)."""
        repo_root, _, db = self._get_db(repo_path)
        clamped = max(1, min(int(timeout_sec), 60))
        pkey = self._project_key(repo_root)
        deadline = time.monotonic() + clamped

        def _current_active() -> tuple[set[str], set[str], set[str]]:
            w = {
                tid
                for (pk, rid, tid), j in self._active_jobs.items()
                if pk == pkey and rid == run_id and not j.done_event.is_set()
            }
            r = {
                tid
                for (pk, rid, tid), j in self._active_reviews.items()
                if pk == pkey and rid == run_id and not j.done_event.is_set()
            }
            i = {
                tid
                for (pk, rid, tid), j in self._active_integrations.items()
                if pk == pkey and rid == run_id and not j.done_event.is_set()
            }
            return w, r, i

        completed_wait = True
        with self._jobs_lock:
            init_w, init_r, init_i = _current_active()
            if init_w or init_r or init_i:
                completed_wait = False
                while True:
                    cur_w, cur_r, cur_i = _current_active()
                    if (
                        (init_w - cur_w)
                        or (init_r - cur_r)
                        or (init_i - cur_i)
                        or (not cur_w and not cur_r and not cur_i)
                    ):
                        completed_wait = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._state_cond.wait(timeout=rem)

        snap = self.get_snapshot(str(repo_root), run_id=run_id)
        with self._jobs_lock:
            rem_w, rem_r, rem_i = _current_active()
        return {
            "run_id": run_id,
            "completed_wait": completed_wait,
            "active_task_ids": sorted(rem_w),
            "active_review_task_ids": sorted(rem_r),
            "active_integration_task_ids": sorted(rem_i),
            "tasks_summary": [
                {"id": t["id"], "status": t["status"], "retry_count": t["retry_count"]}
                for t in snap.get("tasks", [])
            ],
            "notifications": snap.get("notifications", []),
        }

    def _render_reviewer_prompt(
        self,
        run: dict[str, Any],
        task: dict[str, Any],
        review_ctx: dict[str, Any],
        schema_path: Path,
        result_path: Path,
    ) -> str:
        role_md = load_role_prompt(self.home, "reviewer")
        parts = [
            role_md.strip(),
            "",
            "## Review Target",
            f"- Run ID: `{run['run_id']}`",
            f"- Task ID: `{task['task_id']}`",
            f"- Title: {task['title']}",
            f"- Declared Scope: `{json.dumps(task['scope'], ensure_ascii=False)}`",
            f"- Contract Status: `{review_ctx.get('contract_status')}`",
            f"- Scope Violations: `{json.dumps(review_ctx.get('scope_violations') or [], ensure_ascii=False)}`",
            "",
            "### Task Description",
            task["description"].strip(),
            "",
            "### Worker Result Summary",
            json.dumps(review_ctx.get("worker_result") or {}, indent=2, ensure_ascii=False),
            "",
            "### Git Diff",
            "```diff",
            (review_ctx.get("diff") or "(no diff)").strip(),
            "```",
            "",
            "## Output Contract",
            f"- Schema path: `{schema_path}`",
            f"- Output file path: `{result_path}`",
            "- Ensure your final message is valid JSON conforming strictly to review_result.schema.json.",
        ]
        return "\n".join(parts).strip() + "\n"

    def run_review(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        reviewer_adapter: str | None = None,
        reviewer_model: str | None = None,
        reviewer_reasoning_effort: str | None = None,
        auto_apply: bool = True,
        auto_rework: bool | None = None,
        async_mode: bool = True,
    ) -> dict[str, Any]:
        """Run an independent Reviewer Agent against a task in REVIEW status."""
        repo_root, _, db = self._get_db(repo_path)
        run = db.get_run(run_id)
        task = db.get_task(run_id, task_id)
        if not run or not task:
            raise ValueError(f"Run '{run_id}' or task '{task_id}' not found")
        if task["status"] != TaskStatus.REVIEW.value:
            return {
                "started": False,
                "reason": f"TASK_NOT_IN_REVIEW_STATUS_{task['status']}",
                "status": task["status"],
            }
        wt_str = task.get("worktree_path")
        if not wt_str or not Path(wt_str).is_dir():
            return {"started": False, "reason": "WORKTREE_MISSING"}

        job_key = (self._project_key(repo_root), run_id, task_id)
        with self._jobs_lock:
            existing = self._active_reviews.get(job_key)
            if existing is not None and not existing.done_event.is_set():
                return {"started": False, "reason": "REVIEW_ALREADY_RUNNING"}

        chosen_adapter = reviewer_adapter or str(self.global_config.get("reviewer_adapter") or "codex")
        chosen_model = (
            reviewer_model
            if reviewer_model is not None
            else (self.global_config.get("reviewer_model") or self.global_config.get("default_model"))
        )
        chosen_effort = (
            reviewer_reasoning_effort
            if reviewer_reasoning_effort is not None
            else self.global_config.get("default_reasoning_effort")
        )
        adapter = self.registry.get(chosen_adapter)
        pf = adapter.preflight(force=False)
        if not pf.ok:
            return {"started": False, "reason": pf.status, "preflight": pf.to_dict()}

        wt_path = Path(wt_str)
        review_ctx = self.get_task_review(str(repo_root), run_id, task_id)
        attempt_no = int(review_ctx.get("attempt_no") or 0)
        orch_dir = wt_path / ".orchestrator"
        orch_dir.mkdir(parents=True, exist_ok=True)

        review_schema_obj = load_schema(self.home, "review_result.schema.json")
        schema_path = orch_dir / "review_result.schema.json"
        schema_path.write_text(json.dumps(review_schema_obj, indent=2), encoding="utf-8")
        result_path = orch_dir / "review-result.json"
        if result_path.exists():
            result_path.unlink()

        prompt = self._render_reviewer_prompt(run, task, review_ctx, schema_path, result_path)
        run_log_dir = self.home / "runtime" / "logs" / run_id
        run_log_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_log_dir / f"{task_id}-review-{attempt_no}.log"
        prompt_path = run_log_dir / f"{task_id}-review-{attempt_no}.prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")

        eff_auto_rework = (
            bool(auto_rework) if auto_rework is not None else bool(run.get("auto_rework", 0))
        )
        cancel_event = threading.Event()
        done_event = threading.Event()

        mock_beh = dict(self._mock_behaviors.get(f"{task_id}:review") or self._mock_behaviors.get(task_id) or {})
        if chosen_adapter == "mock" and not str(mock_beh.get("mode", "")).startswith("review_"):
            mock_beh.setdefault("is_review", True)

        ctx = TaskExecutionContext(
            run_id=run_id,
            task_id=task_id,
            worktree_path=wt_path,
            prompt=prompt,
            schema_path=schema_path,
            result_path=result_path,
            log_path=log_path,
            model=str(chosen_model) if chosen_model else None,
            reasoning_effort=str(chosen_effort) if chosen_effort else None,
            wall_timeout_sec=int(self.global_config.get("wall_timeout_sec", 1200)),
            idle_timeout_sec=int(self.global_config.get("idle_timeout_sec", 300)),
            cancel_event=cancel_event,
            sandbox_override="read-only",
            mock_behavior=mock_beh,
        )

        outcome_holder: dict[str, Any] = {}

        def _review_runner() -> None:
            try:
                raw_out = adapter.run(ctx)
                parsed_log = parse_attempt_log(
                    log_path, chosen_adapter, requested_model=str(chosen_model) if chosen_model else None
                )
                eff_model = raw_out.resolved_model or str(parsed_log.get("resolved_model") or "")
                if not result_path.is_file():
                    raise ValueError(f"Reviewer result JSON missing at {result_path}")
                parsed_rev = json.loads(result_path.read_text(encoding="utf-8"))
                jsonschema.validate(instance=parsed_rev, schema=review_schema_obj)

                decision = str(parsed_rev["decision"]).strip().lower()
                feedback = str(parsed_rev.get("feedback") or parsed_rev.get("summary") or "")
                summary = str(parsed_rev.get("summary") or "")
                issues = list(parsed_rev.get("issues") or [])
                tests_verified = list(parsed_rev.get("tests_verified") or [])

                outcome_holder["review"] = {
                    "decision": decision,
                    "summary": summary,
                    "issues": issues,
                    "tests_verified": tests_verified,
                    "feedback": feedback,
                    "reviewer_adapter": chosen_adapter,
                    "reviewer_model": eff_model,
                    "log_path": str(log_path),
                }

                if auto_apply:
                    apply_res = self.submit_review(
                        repo_path=str(repo_root),
                        run_id=run_id,
                        task_id=task_id,
                        decision=decision,
                        feedback=feedback,
                        reviewer_adapter=chosen_adapter,
                        reviewer_model=eff_model,
                        summary=summary,
                        issues=issues,
                        tests_verified=tests_verified,
                        log_path=str(log_path),
                    )
                    outcome_holder["applied"] = apply_res
                    if (
                        decision == "request_changes"
                        and apply_res.get("status") == TaskStatus.READY.value
                        and eff_auto_rework
                    ):
                        self.dispatch_task(
                            repo_path=str(repo_root),
                            run_id=run_id,
                            task_id=task_id,
                            async_mode=True,
                        )
            except Exception as exc:  # noqa: BLE001
                outcome_holder["error"] = str(exc)
                db.update_task_fields(
                    run_id,
                    task_id,
                    last_error=f"Reviewer error: {exc}",
                )
            finally:
                with self._jobs_lock:
                    done_event.set()
                    self._active_reviews.pop(job_key, None)
                    self._state_cond.notify_all()

        thread = threading.Thread(
            target=_review_runner,
            name=f"orch-rev-{run_id}-{task_id}",
            daemon=True,
        )
        rev_job = _ActiveJob(
            run_id=run_id,
            task_id=task_id,
            thread=thread,
            done_event=done_event,
            cancel_event=cancel_event,
        )
        with self._jobs_lock:
            self._active_reviews[job_key] = rev_job
        thread.start()

        if not async_mode:
            thread.join()
            return {
                "started": True,
                "run_id": run_id,
                "task_id": task_id,
                "reviewer_adapter": chosen_adapter,
                "status": (db.get_task(run_id, task_id) or {}).get("status"),
                **outcome_holder,
            }

        return {
            "started": True,
            "run_id": run_id,
            "task_id": task_id,
            "reviewer_adapter": chosen_adapter,
            "status": "REVIEWING",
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
            base_ref = str(run.get("integration_branch") or run["base_branch"])
            facts, diff_text = collect_git_facts(
                wt_path, base_ref, task["scope"], max_diff_chars=max_diff_chars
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
        reviewer_adapter: str | None = None,
        reviewer_model: str | None = None,
        summary: str | None = None,
        issues: list[dict[str, Any]] | None = None,
        tests_verified: list[dict[str, Any]] | None = None,
        log_path: str | None = None,
    ) -> dict[str, Any]:
        _, _, db = self._get_db(repo_path)
        task = db.get_task(run_id, task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")
        attempt = db.get_latest_attempt(run_id, task_id)
        attempt_no = int(attempt["attempt_no"]) if attempt else 0

        normalized = decision.strip().lower()
        if normalized not in {"approve", "request_changes", "needs_human"}:
            raise ValueError("decision must be 'approve', 'request_changes', or 'needs_human'")

        db.add_review(
            run_id,
            task_id,
            attempt_no,
            normalized,
            feedback,
            reviewer_adapter=reviewer_adapter,
            reviewer_model=reviewer_model,
            summary=summary,
            issues=issues,
            tests_verified=tests_verified,
            log_path=log_path,
        )

        if normalized == "approve":
            db.update_task_fields(run_id, task_id, status=TaskStatus.APPROVED.value, last_error=None)
            newly_ready = db.unlock_ready_tasks(run_id)
            run = db.get_run(run_id)
            integration_started = None
            if run and run.get("auto_integrate"):
                integration_started = self.integrate_task(
                    repo_path=str(run["repo_path"]),
                    run_id=run_id,
                    task_id=task_id,
                    async_mode=True,
                )
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": TaskStatus.APPROVED.value,
                "newly_ready_tasks": newly_ready,
                "auto_integration": integration_started,
                "run_status": run["status"] if run else RunStatus.ACTIVE.value,
            }

        if normalized == "needs_human":
            reason = feedback or summary or "Reviewer requested human intervention"
            db.update_task_fields(
                run_id,
                task_id,
                status=TaskStatus.NEEDS_HUMAN.value,
                last_error=reason,
            )
            self._emit_needs_human_notification(
                db,
                run_id,
                task_id,
                "REVIEWER_NEEDS_HUMAN",
                f"Reviewer escalated task '{task_id}': {reason}",
            )
            db.unlock_ready_tasks(run_id)
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": TaskStatus.NEEDS_HUMAN.value,
                "circuit_breaker_triggered": False,
            }

        # request_changes -> rework or circuit break to NEEDS_HUMAN
        cur_retries = int(task["retry_count"])
        max_ret = int(task["max_retries"])
        if cur_retries >= max_ret:
            reason = f"Max retries ({max_ret}) reached after review feedback: {feedback}"
            db.update_task_fields(
                run_id,
                task_id,
                status=TaskStatus.NEEDS_HUMAN.value,
                last_error=reason,
            )
            self._emit_needs_human_notification(
                db,
                run_id,
                task_id,
                "REVIEW_MAX_RETRIES",
                f"Task '{task_id}' hit max_retries ({max_ret}) after review: {feedback}",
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

    def list_all_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        """List orchestration runs across all project databases under ORCHESTRATOR_HOME."""
        projects_root = self.home / "runtime" / "p"
        if not projects_root.is_dir():
            return []
        all_runs: list[dict[str, Any]] = []
        for db_file in projects_root.glob("*/state.db"):
            try:
                db = ProjectDB(db_file)
                for run in db.list_runs(limit=limit):
                    run["project_hash"] = db_file.parent.name
                    run["repo_name"] = Path(run["repo_path"]).name or run["repo_path"]
                    all_runs.append(run)
            except Exception:  # noqa: BLE001
                continue
        all_runs.sort(key=lambda r: float(r.get("updated_at") or 0.0), reverse=True)
        return all_runs[: int(limit)]

    def get_runtime_settings(self) -> dict[str, Any]:
        """Return effective runtime settings and model/reasoning defaults for the UI."""
        codex_defaults = resolve_codex_defaults()
        codex_cfg = load_adapter_config(self.home, "codex")
        raw_suggested = [str(m) for m in (codex_cfg.get("suggested_models") or []) if str(m).strip()]
        seen: set[str] = set()
        suggested_models: list[str] = []
        for candidate in [
            codex_defaults.get("model"),
            self.global_config.get("default_model"),
            *raw_suggested,
        ]:
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() not in seen:
                seen.add(candidate.strip())
                suggested_models.append(candidate.strip())

        return {
            "default_adapter": str(self.global_config.get("default_adapter") or "codex"),
            "default_model": self.global_config.get("default_model"),
            "default_reasoning_effort": self.global_config.get("default_reasoning_effort"),
            "max_concurrency": int(self.global_config.get("max_concurrency", 2)),
            "auto_review": bool(self.global_config.get("auto_review", False)),
            "auto_rework": bool(self.global_config.get("auto_rework", False)),
            "available_adapters": self.registry.available_adapters(),
            "codex_defaults": codex_defaults,
            "suggested_models": suggested_models,
            "reasoning_effort_options": ["low", "medium", "high", "xhigh"],
        }

    def update_runtime_settings(
        self,
        default_adapter: str | None = None,
        default_model: str | None = None,
        default_reasoning_effort: str | None = None,
        max_concurrency: int | None = None,
        auto_review: bool | None = None,
        auto_rework: bool | None = None,
    ) -> dict[str, Any]:
        """Update and persist global runtime settings (pass '' to clear model/effort back to default)."""
        if default_adapter is not None:
            cleaned_adapter = default_adapter.strip()
            if cleaned_adapter not in self.registry.available_adapters():
                raise ValueError(f"Unknown adapter '{cleaned_adapter}'")
            self.global_config["default_adapter"] = cleaned_adapter

        if default_model is not None:
            cleaned_model = default_model.strip()
            self.global_config["default_model"] = cleaned_model if cleaned_model else None

        if default_reasoning_effort is not None:
            cleaned_effort = default_reasoning_effort.strip().lower()
            if cleaned_effort and cleaned_effort not in {"low", "medium", "high", "xhigh"}:
                raise ValueError(
                    f"Unsupported reasoning_effort '{cleaned_effort}'; expected low/medium/high/xhigh"
                )
            self.global_config["default_reasoning_effort"] = cleaned_effort if cleaned_effort else None

        if max_concurrency is not None:
            self.global_config["max_concurrency"] = max(1, min(int(max_concurrency), 8))

        if auto_review is not None:
            self.global_config["auto_review"] = bool(auto_review)

        if auto_rework is not None:
            self.global_config["auto_rework"] = bool(auto_rework)

        save_global_config(self.home, self.global_config)
        return self.get_runtime_settings()

    def get_board_state(
        self, repo_path: str | None = None, run_id: str | None = None
    ) -> dict[str, Any]:
        """Return full dashboard payload across projects for the MCP App board."""
        runs = self.list_all_runs(limit=30)
        selected_repo = repo_path.strip() if isinstance(repo_path, str) and repo_path.strip() else None
        selected_run_id = run_id.strip() if isinstance(run_id, str) and run_id.strip() else None

        if selected_repo is None and selected_run_id is not None:
            for r in runs:
                if r["run_id"] == selected_run_id:
                    selected_repo = r["repo_path"]
                    break

        if selected_repo is None and runs:
            selected_repo = runs[0]["repo_path"]
            selected_run_id = selected_run_id or runs[0]["run_id"]

        snapshot: dict[str, Any] | None = None
        if selected_repo:
            try:
                snapshot = self.get_snapshot(selected_repo, run_id=selected_run_id)
                if snapshot.get("run"):
                    selected_run_id = snapshot["run"]["run_id"]
            except (FileNotFoundError, ValueError):
                snapshot = None

        return {
            "selected_repo": selected_repo,
            "selected_run_id": selected_run_id,
            "runs": runs,
            "snapshot": snapshot,
            "notifications": snapshot.get("notifications", []) if snapshot else [],
            "available_adapters": self.registry.available_adapters(),
            "settings": self.get_runtime_settings(),
        }

    def ack_notification(self, repo_path: str, notification_id: int) -> dict[str, Any]:
        """Acknowledge a NEEDS_HUMAN or warning notification."""
        _, _, db = self._get_db(repo_path)
        acked = db.ack_notification(notification_id)
        return {"ok": acked, "notification_id": int(notification_id)}

    def get_task_debug(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        attempt_no: int | None = None,
    ) -> dict[str, Any]:
        """Return deep debugging telemetry (prompt, command, timeline, logs, diff, reviews) for one task."""
        _, _, db = self._get_db(repo_path)
        run = db.get_run(run_id)
        task = db.get_task(run_id, task_id)
        if not run or not task:
            raise ValueError(f"Run '{run_id}' or task '{task_id}' not found")

        attempts = db.list_attempts(run_id, task_id)
        if attempt_no is not None:
            selected = db.get_attempt(run_id, task_id, attempt_no)
        else:
            selected = attempts[0] if attempts else None

        wt_path = Path(task["worktree_path"]) if task.get("worktree_path") else None
        diff_text = ""
        git_facts_dict = selected["git_facts"] if selected else None
        scope_violations = selected["scope_violations"] if selected else []

        if wt_path and wt_path.exists():
            max_diff_chars = int(self.global_config.get("max_diff_chars", 24000))
            base_ref = str(run.get("integration_branch") or run["base_branch"])
            facts, diff_text = collect_git_facts(
                wt_path, base_ref, task["scope"], max_diff_chars=max_diff_chars
            )
            git_facts_dict = facts.to_dict()
            scope_violations = facts.scope_violations

        prompt_text = ""
        if selected and selected.get("prompt_path"):
            pp = Path(selected["prompt_path"])
            if pp.is_file():
                prompt_text = pp.read_text(encoding="utf-8", errors="replace")
        if not prompt_text and wt_path:
            wt_prompt = wt_path / ".orchestrator" / "prompt.md"
            if wt_prompt.is_file():
                prompt_text = wt_prompt.read_text(encoding="utf-8", errors="replace")

        log_tail = ""
        events_summary = selected.get("events_summary") if selected else []
        resolved_model = selected.get("resolved_model") if selected else ""
        token_usage = selected.get("token_usage") if selected else None
        duration_sec = selected.get("duration_sec") if selected else None

        if selected and selected.get("log_path"):
            lp = Path(selected["log_path"])
            if lp.is_file():
                lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                log_tail = "\n".join(lines[-120:])
                if task["status"] == TaskStatus.RUNNING.value and selected.get("started_at"):
                    duration_sec = round(max(0.0, time.time() - float(selected["started_at"])), 1)
                    live = parse_attempt_log(
                        lp,
                        str(selected.get("adapter_name") or task["adapter"]),
                        requested_model=selected.get("requested_model") or task.get("model"),
                    )
                    events_summary = live["events_summary"]
                    token_usage = live["token_usage"] or token_usage
                    if not resolved_model or resolved_model.startswith("default"):
                        resolved_model = str(live["resolved_model"] or resolved_model)

        if not resolved_model:
            resolved_model = str(
                parse_attempt_log(
                    None, task["adapter"], requested_model=task.get("model")
                ).get("resolved_model")
                or ""
            )

        selected_summary = None
        if selected:
            selected_summary = {
                "attempt_no": selected["attempt_no"],
                "adapter_name": selected["adapter_name"],
                "adapter_version": selected["adapter_version"],
                "requested_model": selected.get("requested_model"),
                "resolved_model": resolved_model,
                "reasoning_effort": selected.get("reasoning_effort"),
                "command_argv": selected.get("command_argv") or [],
                "prompt_path": selected.get("prompt_path"),
                "log_path": selected.get("log_path"),
                "started_at": selected.get("started_at"),
                "finished_at": selected.get("finished_at"),
                "duration_sec": duration_sec,
                "exit_code": selected.get("exit_code"),
                "termination_reason": selected.get("termination_reason"),
                "contract_status": selected.get("contract_status"),
                "token_usage": token_usage,
                "events_summary": events_summary or [],
                "prompt_text": prompt_text,
                "log_tail": log_tail,
            }

        return {
            "repo_path": str(run["repo_path"]),
            "run_id": run_id,
            "task_id": task_id,
            "task": {
                "id": task["task_id"],
                "title": task["title"],
                "description": task["description"],
                "status": task["status"],
                "adapter": task["adapter"],
                "role": task["role"],
                "model": task.get("model"),
                "resolved_model": resolved_model,
                "reasoning_effort": task.get("reasoning_effort"),
                "scope": task["scope"],
                "depends_on": task["depends_on"],
                "retry_count": task["retry_count"],
                "max_retries": task["max_retries"],
                "worktree_path": task["worktree_path"],
                "branch_name": task["branch_name"],
                "worker_pid": task.get("worker_pid"),
                "last_error": task["last_error"],
            },
            "attempts": [
                {
                    "attempt_no": a["attempt_no"],
                    "adapter_name": a["adapter_name"],
                    "resolved_model": a.get("resolved_model"),
                    "exit_code": a.get("exit_code"),
                    "contract_status": a.get("contract_status"),
                    "duration_sec": a.get("duration_sec"),
                }
                for a in attempts
            ],
            "selected_attempt": selected_summary,
            "contract_status": selected.get("contract_status") if selected else None,
            "worker_result": selected.get("result") if selected else None,
            "git_facts": git_facts_dict,
            "scope_violations": scope_violations,
            "diff": diff_text,
            "reviews": db.get_reviews(run_id, task_id),
            "integrations": db.list_integrations(run_id, task_id),
        }

    def integrate_task(
        self,
        repo_path: str,
        run_id: str,
        task_id: str,
        test_commands: list[list[str] | str] | None = None,
        auto_rework: bool | None = None,
        async_mode: bool = True,
    ) -> dict[str, Any]:
        """Merge an APPROVED task branch into the run's integration branch and run integration tests."""
        repo_root, rt_dir, db = self._get_db(repo_path)
        run = db.get_run(run_id)
        task = db.get_task(run_id, task_id)
        if not run or not task:
            raise ValueError(f"Run '{run_id}' or task '{task_id}' not found")
        if task["status"] != TaskStatus.APPROVED.value:
            return {
                "started": False,
                "reason": f"TASK_NOT_APPROVED_IN_STATUS_{task['status']}",
                "status": task["status"],
            }

        task_branch = task.get("branch_name")
        if not task_branch:
            return {"started": False, "reason": "TASK_BRANCH_MISSING"}

        job_key = (self._project_key(repo_root), run_id, task_id)
        with self._jobs_lock:
            existing = self._active_integrations.get(job_key)
            if existing is not None and not existing.done_event.is_set():
                return {"started": False, "reason": "INTEGRATION_ALREADY_RUNNING"}

        integration_branch = ensure_integration_branch(
            repo_root,
            run["base_branch"],
            str(run.get("integration_branch") or f"orch/{run_id}/integration"),
        )
        if not run.get("integration_branch"):
            with db._connect() as conn:
                conn.execute(
                    "UPDATE runs SET integration_branch = ? WHERE run_id = ?",
                    (integration_branch, run_id),
                )

        attempt = db.get_latest_attempt(run_id, task_id)
        attempt_no = int(attempt["attempt_no"]) if attempt else 0
        eff_auto_rework = (
            bool(auto_rework) if auto_rework is not None else bool(run.get("auto_rework", 0))
        )
        eff_test_cmds = (
            list(test_commands)
            if test_commands is not None
            else load_integration_test_commands(repo_root)
        )
        int_wt_path = rt_dir / "wt" / "_int"
        log_dir = self.home / "runtime" / "logs" / run_id

        db.update_task_fields(run_id, task_id, status=TaskStatus.INTEGRATING.value, last_error=None)
        integration_id = db.record_integration_start(
            run_id=run_id,
            task_id=task_id,
            attempt_no=attempt_no,
            source_branch=str(task_branch),
            target_branch=integration_branch,
        )

        cancel_event = threading.Event()
        done_event = threading.Event()
        outcome_holder: dict[str, Any] = {}

        def _integration_runner() -> None:
            try:
                with self._integration_lock:
                    wt_str = task.get("worktree_path")
                    if wt_str and Path(wt_str).is_dir():
                        snapshot_dirty_worktree(Path(wt_str), task_id)

                    outcome = run_integration_merge(
                        repo_root=repo_root,
                        task_branch=str(task_branch),
                        integration_branch=integration_branch,
                        integration_wt_path=int_wt_path,
                        test_commands=eff_test_cmds,
                        log_dir=log_dir,
                        task_id=task_id,
                        attempt_no=attempt_no,
                        wall_timeout_sec=int(self.global_config.get("wall_timeout_sec", 600)),
                        idle_timeout_sec=int(self.global_config.get("idle_timeout_sec", 180)),
                    )

                db.record_integration_finish(
                    integration_id=integration_id,
                    status=outcome.status,
                    pre_merge_sha=outcome.pre_merge_sha,
                    merged_sha=outcome.merged_sha,
                    conflict_files=outcome.conflict_files,
                    test_results=outcome.test_results,
                    error_message=outcome.error_message,
                )
                outcome_holder["integration"] = outcome.to_dict()

                if outcome.status == "MERGED":
                    if bool(self.global_config.get("auto_cleanup_merged", True)):
                        wt_str = task.get("worktree_path")
                        if wt_str:
                            remove_worktree(
                                repo_root, Path(wt_str), branch_name=str(task_branch), delete_branch=False
                            )
                        db.update_task_fields(
                            run_id,
                            task_id,
                            status=TaskStatus.MERGED.value,
                            worktree_path=None,
                            last_error=None,
                        )
                    else:
                        db.update_task_fields(
                            run_id,
                            task_id,
                            status=TaskStatus.MERGED.value,
                            last_error=None,
                        )
                    newly_ready = db.unlock_ready_tasks(run_id)
                    cur_run = db.get_run(run_id)
                    if (
                        cur_run
                        and cur_run.get("auto_integrate")
                        and cur_run.get("auto_review")
                        and newly_ready
                    ):
                        self.dispatch_ready(str(repo_root), run_id, async_mode=True)
                else:
                    # CONFLICT / TEST_FAILED / ERROR -> record feedback & rework or circuit-break
                    if outcome.status == "CONFLICT":
                        feedback = (
                            f"Merge conflict against '{integration_branch}' in files: "
                            f"{', '.join(outcome.conflict_files) or 'unknown'}. {outcome.error_message}"
                        )
                        notif_code = "MERGE_CONFLICT"
                    elif outcome.status == "TEST_FAILED":
                        failed_tests = [tr for tr in outcome.test_results if not tr.get("passed")]
                        tails = "\n".join(
                            f"- `{ft['command']}` (exit={ft['exit_code']}):\n{ft.get('output_tail', '')[-600:]}"
                            for ft in failed_tests[:2]
                        )
                        feedback = f"Integration test failed after merging into '{integration_branch}' (rolled back).\n{tails}"
                        notif_code = "INTEGRATION_TEST_FAILED"
                    else:
                        feedback = f"Integration error: {outcome.error_message}"
                        notif_code = "INTEGRATION_ERROR"

                    db.add_review(
                        run_id=run_id,
                        task_id=task_id,
                        attempt_no=attempt_no,
                        decision="request_changes",
                        feedback=feedback,
                        reviewer_adapter="integration",
                        summary=outcome.error_message,
                    )

                    cur_task = db.get_task(run_id, task_id)
                    cur_retries = int(cur_task["retry_count"]) if cur_task else int(task["retry_count"])
                    max_ret = int(cur_task["max_retries"]) if cur_task else int(task["max_retries"])
                    if cur_retries >= max_ret:
                        db.update_task_fields(
                            run_id,
                            task_id,
                            status=TaskStatus.NEEDS_HUMAN.value,
                            last_error=feedback,
                        )
                        self._emit_needs_human_notification(
                            db,
                            run_id,
                            task_id,
                            notif_code,
                            f"Task '{task_id}' failed integration ({outcome.status}) after {cur_retries}/{max_ret} retries: {outcome.error_message}",
                        )
                        db.unlock_ready_tasks(run_id)
                    else:
                        db.update_task_fields(
                            run_id,
                            task_id,
                            status=TaskStatus.READY.value,
                            retry_count=cur_retries + 1,
                            last_error=feedback,
                        )
                        db.unlock_ready_tasks(run_id)
                        if eff_auto_rework:
                            self.dispatch_task(
                                repo_path=str(repo_root),
                                run_id=run_id,
                                task_id=task_id,
                                async_mode=True,
                            )
            except Exception as exc:  # noqa: BLE001
                db.record_integration_finish(
                    integration_id=integration_id,
                    status="ERROR",
                    pre_merge_sha="",
                    merged_sha="",
                    conflict_files=[],
                    test_results=[],
                    error_message=str(exc),
                )
                db.update_task_fields(
                    run_id,
                    task_id,
                    status=TaskStatus.FAILED.value,
                    last_error=f"Integration exception: {exc}",
                )
                db.unlock_ready_tasks(run_id)
                outcome_holder["error"] = str(exc)
            finally:
                with self._jobs_lock:
                    done_event.set()
                    self._active_integrations.pop(job_key, None)
                    self._state_cond.notify_all()

        thread = threading.Thread(
            target=_integration_runner,
            name=f"orch-int-{run_id}-{task_id}",
            daemon=True,
        )
        int_job = _ActiveJob(
            run_id=run_id,
            task_id=task_id,
            thread=thread,
            done_event=done_event,
            cancel_event=cancel_event,
        )
        with self._jobs_lock:
            self._active_integrations[job_key] = int_job
        thread.start()

        if not async_mode:
            thread.join()
            updated = db.get_task(run_id, task_id)
            return {
                "started": True,
                "run_id": run_id,
                "task_id": task_id,
                "integration_branch": integration_branch,
                "status": updated["status"] if updated else TaskStatus.FAILED.value,
                **outcome_holder,
            }

        return {
            "started": True,
            "run_id": run_id,
            "task_id": task_id,
            "integration_branch": integration_branch,
            "status": TaskStatus.INTEGRATING.value,
        }

    def get_delivery_report(self, repo_path: str, run_id: str) -> dict[str, Any]:
        """Return final integration branch summary, per-task merge outcomes, and merge command."""
        repo_root, _, db = self._get_db(repo_path)
        run = db.get_run(run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")
        tasks = db.list_tasks(run_id)
        int_branch = str(run.get("integration_branch") or f"orch/{run_id}/integration")
        summary = collect_delivery_summary(repo_root, run["base_branch"], int_branch)
        all_merged = bool(tasks) and all(t["status"] == TaskStatus.MERGED.value for t in tasks)
        integrations = db.list_integrations(run_id)
        return {
            "run_id": run_id,
            "repo_path": str(repo_root),
            "goal": run["goal"],
            "run_status": run["status"],
            "ready_for_merge": all_merged,
            "delivery_summary": summary,
            "tasks": [
                {
                    "id": t["task_id"],
                    "title": t["title"],
                    "status": t["status"],
                    "branch_name": t.get("branch_name"),
                    "retry_count": t["retry_count"],
                }
                for t in tasks
            ],
            "integrations": integrations,
        }

    def task_action(
        self,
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
        """Execute an interactive board action and return updated board_state."""
        act = action.strip().lower()
        _, _, db = self._get_db(repo_path)
        task = db.get_task(run_id, task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found in run '{run_id}'")

        ok = True
        error = ""
        result: dict[str, Any]

        if act in {"dispatch", "retry"}:
            updates: dict[str, Any] = {}
            if model is not None:
                updates["model"] = model.strip() or None
            if reasoning_effort is not None:
                updates["reasoning_effort"] = reasoning_effort.strip().lower() or None
            if updates:
                db.update_task_fields(run_id, task_id, **updates)
            result = self.dispatch_task(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                adapter_name=adapter_name or None,
                async_mode=True,
            )
            if not result.get("dispatched"):
                ok = False
                error = str(result.get("reason") or "DISPATCH_FAILED")
        elif act == "cancel":
            result = self.cancel_or_cleanup(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                action="cancel",
            )
        elif act == "cleanup":
            result = self.cancel_or_cleanup(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                action="cleanup",
                delete_branch=delete_branch,
            )
        elif act in {"approve", "request_changes", "needs_human"}:
            result = self.submit_review(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                decision=act,
                feedback=feedback,
            )
        elif act == "run_review":
            result = self.run_review(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                reviewer_adapter=adapter_name or None,
                reviewer_model=model.strip() or None if model is not None else None,
                reviewer_reasoning_effort=(
                    reasoning_effort.strip().lower() or None
                    if reasoning_effort is not None
                    else None
                ),
                auto_apply=True,
                async_mode=True,
            )
            if not result.get("started"):
                ok = False
                error = str(result.get("reason") or "REVIEW_FAILED_TO_START")
        elif act == "integrate":
            result = self.integrate_task(
                repo_path=repo_path,
                run_id=run_id,
                task_id=task_id,
                auto_rework=None,
                async_mode=True,
            )
            if not result.get("started"):
                ok = False
                error = str(result.get("reason") or "INTEGRATION_FAILED_TO_START")
        else:
            raise ValueError(f"Unsupported task action: {action}")

        return {
            "ok": ok,
            "action": act,
            "error": error,
            "result": result,
            "board_state": self.get_board_state(repo_path=repo_path, run_id=run_id),
        }
