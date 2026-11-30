"""Native Windows tests for worktree isolation, .env copy, stdin prompt, and process tree kill."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from agent_orchestrator.windows_proc import run_process_with_timeouts
from agent_orchestrator.worktree import collect_git_facts, create_worktree, remove_worktree


def test_worktree_exclude_env_copy_and_clean_removal(tmp_path: Path, temp_repo: Path) -> None:
    (temp_repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=str(temp_repo), check=True)
    subprocess.run(["git", "commit", "-m", "ignore env"], cwd=str(temp_repo), check=True, capture_output=True)

    (temp_repo / ".env").write_text("API_KEY=local-secret\n", encoding="utf-8")
    (temp_repo / ".agent-orchestrator.yaml").write_text(
        "copy_files:\n  - .env\n", encoding="utf-8"
    )

    wt_path = tmp_path / "wt" / "t1"
    branch = create_worktree(temp_repo, "main", "run-w1", "t1", wt_path)
    assert branch == "orch/run-w1/t1"
    assert (wt_path / ".env").read_text(encoding="utf-8") == "API_KEY=local-secret\n"
    assert (wt_path / ".orchestrator").is_dir()

    # .orchestrator/ must be ignored by git without modifying .gitignore.
    (wt_path / ".orchestrator" / "prompt.md").write_text("secret prompt", encoding="utf-8")
    status_out = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(wt_path), capture_output=True, text=True, check=True
    ).stdout
    assert ".orchestrator" not in status_out
    assert (temp_repo / ".gitignore").read_text(encoding="utf-8") == ".env\n"

    # Modify a tracked file and verify Layer-1 git facts exclude .orchestrator/.
    (wt_path / "src" / "app.py").write_text("def hello():\n    return 'updated'\n", encoding="utf-8")
    facts, diff_txt = collect_git_facts(wt_path, "main", ["src/"])
    assert facts.changed_files == ["src/app.py"]
    assert facts.scope_violations == []
    assert "updated" in diff_txt

    remove_worktree(temp_repo, wt_path, branch_name=branch, delete_branch=True)
    assert not wt_path.exists()


def test_large_stdin_prompt_and_idle_timeout_process_tree_kill(tmp_path: Path, temp_repo: Path) -> None:
    wt_path = tmp_path / "wt" / "t_hang"
    branch = create_worktree(temp_repo, "main", "run-w2", "t_hang", wt_path)

    # 1. Verify >12KB prompt passes cleanly via stdin (beyond Windows 8191-char cmd limit).
    big_prompt = "X" * 14000
    res_ok = run_process_with_timeouts(
        cmd=[sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
        cwd=wt_path,
        stdin_text=big_prompt,
        log_path=tmp_path / "big_stdin.log",
        wall_timeout_sec=10,
        idle_timeout_sec=5,
    )
    assert res_ok.exit_code == 0
    assert "14000" in res_ok.log_tail

    # 2. Spawn hanging parent+grandchild holding a file handle inside wt_path; idle_timeout must tree-kill.
    hang_script = (
        "import subprocess, sys, time; "
        "fh = open('lockfile.tmp', 'w'); "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "time.sleep(60)"
    )
    res_hang = run_process_with_timeouts(
        cmd=[sys.executable, "-c", hang_script],
        cwd=wt_path,
        stdin_text="hi",
        log_path=tmp_path / "hang.log",
        wall_timeout_sec=15,
        idle_timeout_sec=1,
    )
    assert res_hang.termination_reason == "idle_timeout"

    # Worktree removal must succeed after taskkill /T /F released handles.
    remove_worktree(temp_repo, wt_path, branch_name=branch, delete_branch=True)
    assert not wt_path.exists()
