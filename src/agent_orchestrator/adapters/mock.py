"""Deterministic mock adapter for automated tests and local dry runs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..models import (
    AdapterCapabilities,
    PreflightResult,
    RawExecutionOutput,
    TaskExecutionContext,
)
from ..windows_proc import run_process_with_timeouts
from .base import AgentAdapter


class MockAdapter(AgentAdapter):
    """Simulates worker execution inside a real Git worktree."""

    name = "mock"
    capabilities = AdapterCapabilities(
        supports_output_schema=True,
        supports_max_turns=True,
        supports_rpc=False,
        supports_resume=False,
        respects_cwd_sandbox=True,
    )

    def __init__(self, home: Path, config: dict[str, Any] | None = None) -> None:
        self.home = home
        self.config = config or {}

    def preflight(self, force: bool = False) -> PreflightResult:
        if self.config.get("broken"):
            return PreflightResult(
                ok=False,
                adapter_name=self.name,
                status="ADAPTER_BROKEN",
                version="mock-0.1",
                executable=sys.executable,
                details="Mock adapter configured as broken.",
            )
        return PreflightResult(
            ok=True,
            adapter_name=self.name,
            status="OK",
            version="mock-0.1",
            executable=sys.executable,
            details="Mock adapter ready.",
            cached=False,
        )

    def run(self, ctx: TaskExecutionContext) -> RawExecutionOutput:
        orch_dir = ctx.worktree_path / ".orchestrator"
        orch_dir.mkdir(parents=True, exist_ok=True)
        (orch_dir / "prompt.md").write_text(ctx.prompt, encoding="utf-8")

        behavior = dict(self.config.get("default_behavior") or {})
        behavior.update(ctx.mock_behavior or {})

        mode = behavior.get("mode", "success")
        target_file = str(behavior.get("file", "src/output.txt"))
        content = str(behavior.get("content", f"Completed {ctx.task_id}\n"))
        commit = bool(behavior.get("commit", True))
        write_result = bool(behavior.get("write_result", True))
        invalid_result = bool(behavior.get("invalid_result", False))

        if mode == "hang":
            # Spawn a Python child + grandchild that sleep quietly to test idle timeout + tree kill.
            script = (
                "import subprocess, sys, time; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "time.sleep(60)"
            )
            proc_res = run_process_with_timeouts(
                cmd=[sys.executable, "-c", script],
                cwd=ctx.worktree_path,
                stdin_text=ctx.prompt,
                log_path=ctx.log_path,
                wall_timeout_sec=int(behavior.get("wall_timeout_sec", ctx.wall_timeout_sec)),
                idle_timeout_sec=int(behavior.get("idle_timeout_sec", ctx.idle_timeout_sec)),
                on_pid=ctx.on_pid,
                cancel_event=ctx.cancel_event,
            )
            return RawExecutionOutput(proc_res, self.name, "mock-0.1")

        if mode == "fail":
            proc_res = run_process_with_timeouts(
                cmd=[sys.executable, "-c", "import sys; print('mock worker failed'); sys.exit(2)"],
                cwd=ctx.worktree_path,
                stdin_text=ctx.prompt,
                log_path=ctx.log_path,
                wall_timeout_sec=ctx.wall_timeout_sec,
                idle_timeout_sec=ctx.idle_timeout_sec,
                on_pid=ctx.on_pid,
                cancel_event=ctx.cancel_event,
            )
            return RawExecutionOutput(proc_res, self.name, "mock-0.1")

        # Write target file(s) and optionally commit via a short subprocess so on_pid/logs work identically.
        files_to_write: list[tuple[str, str]] = [(target_file, content)]
        for extra in behavior.get("extra_files", []) or []:
            files_to_write.append((str(extra["file"]), str(extra.get("content", "extra\n"))))

        for rel, body in files_to_write:
            out_path = ctx.worktree_path / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(body, encoding="utf-8")

        if commit:
            subprocess.run(["git", "add", "-A"], cwd=str(ctx.worktree_path), check=True)
            subprocess.run(
                ["git", "commit", "-m", f"mock: {ctx.task_id}"],
                cwd=str(ctx.worktree_path),
                check=True,
                capture_output=True,
            )

        if write_result:
            if invalid_result:
                ctx.result_path.write_text("{not valid json", encoding="utf-8")
            else:
                payload = {
                    "status": "completed",
                    "summary": f"Mock completed {ctx.task_id}",
                    "files_changed": [f for f, _ in files_to_write],
                    "tests_run": [
                        {"command": "pytest", "passed": True, "notes": "mock pass"}
                    ],
                    "known_risks": [],
                    "follow_up_notes": "",
                }
                ctx.result_path.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
                )

        proc_res = run_process_with_timeouts(
            cmd=[sys.executable, "-c", "import sys; data = sys.stdin.read(); print(f'stdin_len={len(data)}')"],
            cwd=ctx.worktree_path,
            stdin_text=ctx.prompt,
            log_path=ctx.log_path,
            wall_timeout_sec=ctx.wall_timeout_sec,
            idle_timeout_sec=ctx.idle_timeout_sec,
            on_pid=ctx.on_pid,
            cancel_event=ctx.cancel_event,
        )
        return RawExecutionOutput(proc_res, self.name, "mock-0.1")
