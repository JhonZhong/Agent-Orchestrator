"""Operational CLI for Local Agent Orchestrator (init, preflight, status, cleanup)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .config import ensure_initialized, get_orchestrator_home
from .orchestrator import Orchestrator


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator-cli")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize ~/.agent-orchestrator defaults")
    p_init.add_argument("--overwrite", action="store_true", help="Overwrite existing config files")

    p_pf = sub.add_parser("preflight", help="Verify adapter binary, version, and flags")
    p_pf.add_argument("--adapter", default="codex")
    p_pf.add_argument("--force", action="store_true")

    p_st = sub.add_parser("status", help="Show latest orchestration snapshot for a repo")
    p_st.add_argument("repo_path")
    p_st.add_argument("--run-id", default=None)

    p_cl = sub.add_parser("cleanup", help="Remove a task worktree")
    p_cl.add_argument("repo_path")
    p_cl.add_argument("run_id")
    p_cl.add_argument("task_id")
    p_cl.add_argument("--delete-branch", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "init":
        home = ensure_initialized(get_orchestrator_home(), overwrite=args.overwrite)
        print(json.dumps({"ok": True, "orchestrator_home": str(home)}, indent=2))
        return 0

    orch = Orchestrator()
    if args.command == "preflight":
        res = orch.preflight(adapter_name=args.adapter, force=args.force)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.command == "status":
        res = orch.get_snapshot(args.repo_path, run_id=args.run_id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "cleanup":
        res = orch.cancel_or_cleanup(
            args.repo_path,
            args.run_id,
            args.task_id,
            action="cleanup",
            delete_branch=args.delete_branch,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
