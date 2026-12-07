# Local Agent Orchestrator (V0.3)

A user-level AI coding runtime built for native Windows with:
- **Manager via Antigravity MCP Server + Native MCP App Dashboard (`ui://orchestrator/board.html`)**: Simplified Chinese IDE-grade dashboard openable from the side pane "+" menu (`Orchestrator`), left sidebar, or inline snapshot
- **Full Dispatch Observability**: surfaces `adapter`, `adapter_version`, requested vs resolved model, reasoning effort, exact command argv, persisted prompt archive, live duration, token usage SVG chart, event timeline, and three-layer review diff
- **Interactive Board Actions**: dispatch/retry (with optional model & reasoning effort override), cancel running worker, launch AI review, approve/request changes, integrate/merge branches, and cleanup worktrees directly in the dashboard
- **Parallel Execution & Automated AI Review**: scope-conflict-aware `dispatch_ready`, background `run_review` agents, and `max_retries` circuit breakers with persistent `NEEDS_HUMAN` notifications
- **Automated Integration, Rollback & Final Delivery (V0.3)**: merges `APPROVED` branches serially into `orch/<run_id>/integration` in an isolated `_int` worktree, runs repo `integration_tests` (via `.agent-orchestrator.yaml`), automatically rolls back on conflict or test failure (`git merge --abort` / `git reset --hard`) with rework feedback, and produces `orchestrator_get_delivery_report` (`MERGED` -> `COMPLETED`)
- **Per-project SQLite WAL state machine** with automatic schema migration, DAG validation, lease recovery, and retry circuit breakers
- **Git Worktree isolation** using short paths under `~/.agent-orchestrator/runtime/p/<hash>/wt/<task_id>` and `.git/info/exclude`
- **Pluggable `AgentAdapter` layer** starting with `CodexAdapter` (`codex.yaml` externalized flags + version-cached `--help` probe) and ready for `ClaudeCodeAdapter`, `PiAdapter`, or `AcpAdapter`

## Quickstart

```powershell
# 1. Install Python dependencies
uv sync --dev

# 2. Build the MCP App UI bundle (outputs src/agent_orchestrator/ui_dist/board.html)
cd ui
npm install
npm run build
cd ..

# 3. Initialize ~/.agent-orchestrator
uv run orchestrator-cli init

# 4. Verify Codex CLI binary, version, and flags
uv run orchestrator-cli preflight --adapter codex --force

# 5. Run automated test suite
uv run pytest -v
```

## Live UI Development

Set `ORCHESTRATOR_UI_HTML=<repo-root>\src\agent_orchestrator\ui_dist\board.html` in the MCP server environment, rebuild `ui/` with `npm run build`, and reopen the **Orchestrator** pane to inspect UI edits without restarting the server.

## Extending with New Adapters

1. Add a YAML template under `~/.agent-orchestrator/adapters/<name>.yaml`.
2. Subclass `AgentAdapter` in `src/agent_orchestrator/adapters/<name>.py` implementing `capabilities`, `preflight()`, and `run()`.
3. Register the adapter in `src/agent_orchestrator/adapters/registry.py`.
