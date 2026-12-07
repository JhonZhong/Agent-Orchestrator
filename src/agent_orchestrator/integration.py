"""Integration branch management, conflict-safe merging, test execution, and delivery summaries."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import yaml

from .models import IntegrationOutcome
from .scope import normalize_rel_path
from .windows_proc import run_process_with_timeouts
from .worktree import apply_project_env_config, ensure_git_repo, remove_worktree


def _run_git(cwd: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def ensure_integration_branch(
    repo_path: Path, base_branch: str, integration_branch: str
) -> str:
    """Create the run's isolated integration branch from base_branch if it does not exist."""
    repo_root = ensure_git_repo(repo_path)
    exists = (
        _run_git(
            repo_root,
            ["show-ref", "--verify", f"refs/heads/{integration_branch}"],
            check=False,
        ).returncode
        == 0
    )
    if not exists:
        res = _run_git(
            repo_root,
            ["branch", integration_branch, base_branch],
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to create integration branch '{integration_branch}' from '{base_branch}': "
                f"{res.stderr.strip()}"
            )
    return integration_branch


def load_integration_test_commands(repo_root: Path) -> list[list[str] | str]:
    """Read optional integration_tests commands from <repo_root>/.agent-orchestrator.yaml."""
    cfg_file = repo_root / ".agent-orchestrator.yaml"
    if not cfg_file.is_file():
        return []
    data = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return []
    raw_cmds = data.get("integration_tests") or []
    commands: list[list[str] | str] = []
    for item in raw_cmds:
        if isinstance(item, list) and item:
            commands.append([str(x) for x in item])
        elif isinstance(item, str) and item.strip():
            commands.append(item.strip())
    return commands


def snapshot_dirty_worktree(worktree_path: Path, task_id: str) -> bool:
    """Commit any uncommitted non-internal worker changes so git merge captures everything."""
    if not worktree_path.is_dir():
        return False
    porcelain = _run_git(worktree_path, ["status", "--porcelain"], check=False).stdout.splitlines()
    dirty_paths: list[str] = []
    for line in porcelain:
        if len(line) < 4:
            continue
        p = line[3:].strip().strip('"')
        if " -> " in p:
            p = p.split(" -> ", 1)[1].strip().strip('"')
        norm = normalize_rel_path(p)
        if norm and norm != ".orchestrator" and not norm.startswith(".orchestrator/"):
            dirty_paths.append(norm)

    if not dirty_paths:
        return False

    _run_git(worktree_path, ["add", "-A"], check=True)
    has_staged = _run_git(worktree_path, ["diff", "--cached", "--quiet"], check=False).returncode != 0
    if not has_staged:
        return False
    _run_git(
        worktree_path,
        ["commit", "-m", f"chore(orchestrator): snapshot changes for {task_id}"],
        check=True,
    )
    return True


def _format_cmd_argv(raw_cmd: list[str] | str) -> tuple[list[str], str]:
    if isinstance(raw_cmd, list):
        argv = [str(x) for x in raw_cmd]
        return argv, " ".join(argv)
    cmd_str = str(raw_cmd).strip()
    if os.name == "nt":
        return ["cmd.exe", "/c", cmd_str], cmd_str
    return ["sh", "-c", cmd_str], cmd_str


def run_integration_merge(
    repo_root: Path,
    task_branch: str,
    integration_branch: str,
    integration_wt_path: Path,
    test_commands: list[list[str] | str],
    log_dir: Path,
    task_id: str,
    attempt_no: int,
    wall_timeout_sec: int = 600,
    idle_timeout_sec: int = 180,
) -> IntegrationOutcome:
    """Merge task_branch into integration_branch inside an ephemeral worktree and run tests."""
    if integration_wt_path.exists():
        remove_worktree(repo_root, integration_wt_path, delete_branch=False)
    integration_wt_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    wt_res = _run_git(
        repo_root,
        ["worktree", "add", str(integration_wt_path), integration_branch],
        check=False,
    )
    if wt_res.returncode != 0:
        return IntegrationOutcome(
            status="ERROR",
            source_branch=task_branch,
            target_branch=integration_branch,
            error_message=f"Failed to checkout integration worktree: {wt_res.stderr.strip()}",
        )

    pre_merge_sha = ""
    test_results: list[dict[str, Any]] = []
    try:
        apply_project_env_config(repo_root, integration_wt_path)
        pre_merge_sha = _run_git(integration_wt_path, ["rev-parse", "HEAD"], check=True).stdout.strip()

        merge_res = _run_git(
            integration_wt_path,
            ["merge", "--no-ff", "--no-edit", task_branch],
            check=False,
        )
        if merge_res.returncode != 0:
            conflicts = [
                normalize_rel_path(line)
                for line in _run_git(
                    integration_wt_path, ["diff", "--name-only", "--diff-filter=U"], check=False
                ).stdout.splitlines()
                if line.strip()
            ]
            _run_git(integration_wt_path, ["merge", "--abort"], check=False)
            detail = (merge_res.stderr or merge_res.stdout).strip()
            return IntegrationOutcome(
                status="CONFLICT",
                source_branch=task_branch,
                target_branch=integration_branch,
                pre_merge_sha=pre_merge_sha,
                conflict_files=sorted(set(conflicts)),
                error_message=f"Merge conflict merging '{task_branch}' into '{integration_branch}': {detail}",
            )

        for idx, raw_cmd in enumerate(test_commands, start=1):
            argv, label = _format_cmd_argv(raw_cmd)
            log_path = log_dir / f"{task_id}-int-{attempt_no}-cmd-{idx}.log"
            proc_res = run_process_with_timeouts(
                cmd=argv,
                cwd=integration_wt_path,
                stdin_text=None,
                log_path=log_path,
                wall_timeout_sec=wall_timeout_sec,
                idle_timeout_sec=idle_timeout_sec,
            )
            passed = proc_res.exit_code == 0 and proc_res.termination_reason == "completed"
            test_results.append(
                {
                    "command": label,
                    "passed": passed,
                    "exit_code": proc_res.exit_code,
                    "duration_sec": proc_res.duration_sec,
                    "termination_reason": proc_res.termination_reason,
                    "output_tail": proc_res.log_tail,
                }
            )
            if not passed:
                _run_git(integration_wt_path, ["reset", "--hard", pre_merge_sha], check=False)
                return IntegrationOutcome(
                    status="TEST_FAILED",
                    source_branch=task_branch,
                    target_branch=integration_branch,
                    pre_merge_sha=pre_merge_sha,
                    test_results=test_results,
                    error_message=(
                        f"Integration test failed ({label}, exit={proc_res.exit_code}, "
                        f"reason={proc_res.termination_reason}); rolled back to {pre_merge_sha[:8]}."
                    ),
                )

        merged_sha = _run_git(integration_wt_path, ["rev-parse", "HEAD"], check=True).stdout.strip()
        return IntegrationOutcome(
            status="MERGED",
            source_branch=task_branch,
            target_branch=integration_branch,
            pre_merge_sha=pre_merge_sha,
            merged_sha=merged_sha,
            test_results=test_results,
        )
    except Exception as exc:  # noqa: BLE001
        if pre_merge_sha:
            _run_git(integration_wt_path, ["merge", "--abort"], check=False)
            _run_git(integration_wt_path, ["reset", "--hard", pre_merge_sha], check=False)
        return IntegrationOutcome(
            status="ERROR",
            source_branch=task_branch,
            target_branch=integration_branch,
            pre_merge_sha=pre_merge_sha,
            test_results=test_results,
            error_message=str(exc),
        )
    finally:
        remove_worktree(repo_root, integration_wt_path, delete_branch=False)


def collect_delivery_summary(
    repo_root: Path, base_branch: str, integration_branch: str
) -> dict[str, Any]:
    """Compute final diff & commit summary of integration_branch relative to base_branch."""
    exists = (
        _run_git(
            repo_root, ["show-ref", "--verify", f"refs/heads/{integration_branch}"], check=False
        ).returncode
        == 0
    )
    if not exists:
        return {
            "base_branch": base_branch,
            "integration_branch": integration_branch,
            "head_sha": "",
            "commit_count": 0,
            "changed_files": [],
            "diff_stat": "",
            "merge_command": f"git merge --no-ff {integration_branch}",
        }

    head_sha = _run_git(repo_root, ["rev-parse", integration_branch], check=True).stdout.strip()
    count_str = _run_git(
        repo_root, ["rev-list", "--count", f"{base_branch}..{integration_branch}"], check=True
    ).stdout.strip()
    changed_raw = _run_git(
        repo_root, ["diff", "--name-only", f"{base_branch}...{integration_branch}"], check=True
    ).stdout.splitlines()
    diff_stat = _run_git(
        repo_root, ["diff", "--stat", f"{base_branch}...{integration_branch}"], check=True
    ).stdout.strip()

    return {
        "base_branch": base_branch,
        "integration_branch": integration_branch,
        "head_sha": head_sha,
        "commit_count": int(count_str or "0"),
        "changed_files": sorted({normalize_rel_path(p) for p in changed_raw if p.strip()}),
        "diff_stat": diff_stat,
        "merge_command": f"git merge --no-ff {integration_branch}",
    }
