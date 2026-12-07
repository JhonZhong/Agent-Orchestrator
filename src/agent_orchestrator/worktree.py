"""Git Worktree isolation, Windows-friendly environment init, and Git fact collection."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import yaml

from .models import GitFacts
from .scope import detect_scope_violations, normalize_rel_path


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


def ensure_git_repo(repo_path: Path) -> Path:
    """Verify repo_path is inside a Git work tree and return its top-level directory."""
    if not repo_path.exists():
        raise FileNotFoundError(f"Repository path does not exist: {repo_path}")
    res = _run_git(repo_path, ["rev-parse", "--show-toplevel"], check=False)
    if res.returncode != 0:
        raise ValueError(f"Not a valid Git repository: {repo_path} ({res.stderr.strip()})")
    return Path(res.stdout.strip()).resolve()


def get_current_branch(repo_path: Path) -> str:
    """Return the active branch name (or HEAD commit SHA if detached)."""
    res = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"], check=True)
    branch = res.stdout.strip()
    if branch == "HEAD":
        sha_res = _run_git(repo_path, ["rev-parse", "HEAD"], check=True)
        return sha_res.stdout.strip()
    return branch


def ensure_git_exclude(repo_path: Path, entry: str = ".orchestrator/") -> None:
    """Idempotently append an ignore pattern to <git-common-dir>/info/exclude."""
    res = _run_git(repo_path, ["rev-parse", "--git-common-dir"], check=True)
    common_dir = Path(res.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_path / common_dir).resolve()
    exclude_file = common_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    lines = [ln.strip() for ln in existing.splitlines()]
    if entry.strip() not in lines:
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        with exclude_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{entry.strip()}\n")


def apply_project_env_config(repo_root: Path, worktree_path: Path) -> None:
    """Apply optional project-level .agent-orchestrator.yaml environment hooks."""
    cfg_file = repo_root / ".agent-orchestrator.yaml"
    if not cfg_file.is_file():
        return
    data: dict[str, Any] = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return

    # Copy individual files (e.g. .env) without requiring Windows symlink privileges.
    for rel in data.get("copy_files", []) or []:
        src = (repo_root / str(rel)).resolve()
        dst = (worktree_path / str(rel)).resolve()
        if src.is_file() and str(dst).startswith(str(worktree_path.resolve())):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # Create directory junctions on Windows (or symlinks on POSIX) for shared caches.
    for item in data.get("junction_dirs", []) or []:
        rel = str(item)
        src = (repo_root / rel).resolve()
        dst = worktree_path / rel
        if not src.is_dir() or dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            os.symlink(src, dst, target_is_directory=True)

    # Execute cross-platform setup command arrays inside the new worktree.
    for cmd in data.get("setup_commands", []) or []:
        if isinstance(cmd, list) and cmd:
            subprocess.run([str(x) for x in cmd], cwd=str(worktree_path), check=True)
        elif isinstance(cmd, str) and cmd.strip():
            subprocess.run(cmd, cwd=str(worktree_path), shell=True, check=True)


def _apply_project_env_config(repo_root: Path, worktree_path: Path) -> None:
    apply_project_env_config(repo_root, worktree_path)


def create_worktree(
    repo_path: Path,
    base_branch: str,
    run_id: str,
    task_id: str,
    worktree_path: Path,
    reset_branch: bool = False,
) -> str:
    """Create an isolated Git worktree and task branch, returning the branch name."""
    repo_root = ensure_git_repo(repo_path)
    branch_name = f"orch/{run_id}/{task_id}"

    # Clean up stale worktree directory if retrying cleanly.
    if worktree_path.exists():
        remove_worktree(repo_root, worktree_path, branch_name=None, delete_branch=False)
    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    # Check if branch already exists (e.g. task rework retry).
    branch_exists = (
        _run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{branch_name}"], check=False).returncode == 0
    )
    if branch_exists and reset_branch:
        _run_git(repo_root, ["branch", "-D", branch_name], check=False)
        branch_exists = False

    if branch_exists:
        res = _run_git(repo_root, ["worktree", "add", str(worktree_path), branch_name], check=False)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to attach worktree to existing branch {branch_name}: {res.stderr.strip()}")
    else:
        res = _run_git(
            repo_root,
            ["worktree", "add", "-b", branch_name, str(worktree_path), base_branch],
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed to create worktree at {worktree_path}: {res.stderr.strip()}")

    ensure_git_exclude(repo_root, ".orchestrator/")
    (worktree_path / ".orchestrator").mkdir(parents=True, exist_ok=True)
    apply_project_env_config(repo_root, worktree_path)
    return branch_name


def _is_orchestrator_internal(rel_path: str) -> bool:
    norm = normalize_rel_path(rel_path)
    return norm == ".orchestrator" or norm.startswith(".orchestrator/")


def collect_git_facts(
    worktree_path: Path,
    base_ref: str,
    declared_scope: list[str],
    max_diff_chars: int = 24000,
) -> tuple[GitFacts, str]:
    """Collect Layer-1 Git facts across both committed and uncommitted worktree changes."""
    head_sha = _run_git(worktree_path, ["rev-parse", "HEAD"], check=True).stdout.strip()
    count_str = _run_git(worktree_path, ["rev-list", "--count", f"{base_ref}..HEAD"], check=True).stdout.strip()
    commit_count = int(count_str or "0")

    committed_files_raw = _run_git(
        worktree_path, ["diff", "--name-only", f"{base_ref}...HEAD"], check=True
    ).stdout.splitlines()

    porcelain_lines = _run_git(worktree_path, ["status", "--porcelain"], check=True).stdout.splitlines()
    uncommitted_files: list[str] = []
    for line in porcelain_lines:
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if not _is_orchestrator_internal(path_part):
            uncommitted_files.append(normalize_rel_path(path_part))

    is_dirty = len(uncommitted_files) > 0
    all_changed = sorted(
        {
            normalize_rel_path(p)
            for p in [*committed_files_raw, *uncommitted_files]
            if p.strip() and not _is_orchestrator_internal(p)
        }
    )

    committed_stat = _run_git(
        worktree_path, ["diff", "--stat", f"{base_ref}...HEAD"], check=True
    ).stdout.strip()
    uncommitted_stat = _run_git(worktree_path, ["diff", "--stat", "HEAD"], check=True).stdout.strip()
    stat_parts = [s for s in [committed_stat, uncommitted_stat] if s]
    diff_stat = "\n".join(stat_parts)

    committed_diff = _run_git(worktree_path, ["diff", f"{base_ref}...HEAD"], check=True).stdout
    uncommitted_diff = _run_git(worktree_path, ["diff", "HEAD"], check=True).stdout
    combined_diff = "\n".join(part for part in [committed_diff, uncommitted_diff] if part.strip())
    if len(combined_diff) > max_diff_chars:
        combined_diff = (
            combined_diff[:max_diff_chars]
            + f"\n\n... [diff truncated at {max_diff_chars} chars] ..."
        )

    violations = detect_scope_violations(all_changed, declared_scope)
    facts = GitFacts(
        head_sha=head_sha,
        commit_count=commit_count,
        is_dirty=is_dirty,
        changed_files=all_changed,
        diff_stat=diff_stat,
        scope_violations=violations,
    )
    return facts, combined_diff


def remove_worktree(
    repo_path: Path,
    worktree_path: Path,
    branch_name: str | None = None,
    delete_branch: bool = False,
) -> None:
    """Remove a Git worktree with Windows retry/backoff for transient file handle locks."""
    repo_root = ensure_git_repo(repo_path)
    if worktree_path.exists():
        for attempt in range(5):
            res = _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)], check=False)
            if res.returncode == 0 or not worktree_path.exists():
                break
            time.sleep(0.3 * (attempt + 1))

        if worktree_path.exists():
            shutil.rmtree(worktree_path, ignore_errors=True)

    _run_git(repo_root, ["worktree", "prune"], check=False)

    if delete_branch and branch_name:
        _run_git(repo_root, ["branch", "-D", branch_name], check=False)
