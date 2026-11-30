# Local Agent Orchestrator (V0.1)

A user-level AI coding runtime built for native Windows with:
- **Manager via Antigravity MCP Server (Mode B)** (`orchestrator-mcp` over Stdio)
- **Per-project SQLite WAL state machine** with DAG validation, lease recovery, and retry circuit breakers
- **Git Worktree isolation** using short paths under `~/.agent-orchestrator/runtime/p/<hash>/wt/<task_id>` and `.git/info/exclude`
- **Pluggable `AgentAdapter` layer** starting with `CodexAdapter` (`codex.yaml` externalized flags + version-cached `--help` probe) and ready for `ClaudeCodeAdapter`, `PiAdapter`, or `AcpAdapter`

## Quickstart

```powershell
# 1. Install dependencies
uv sync --dev

# 2. Initialize ~/.agent-orchestrator
uv run orchestrator-cli init

# 3. Verify Codex CLI binary, version, and flags
uv run orchestrator-cli preflight --adapter codex --force

# 4. Run automated test suite
uv run pytest -v
```

## Extending with New Adapters

1. Add a YAML template under `~/.agent-orchestrator/adapters/<name>.yaml`.
2. Subclass `AgentAdapter` in `src/agent_orchestrator/adapters/<name>.py` implementing `capabilities`, `preflight()`, and `run()`.
3. Register the adapter in `src/agent_orchestrator/adapters/registry.py`.
