"""Tests for V0.2a observability, SQLite migration, event parsing, and MCP App tools."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_orchestrator.adapters.codex import CodexAdapter
from agent_orchestrator.config import ensure_initialized, load_adapter_config
from agent_orchestrator.db import ProjectDB
from agent_orchestrator.event_parser import parse_attempt_log
from agent_orchestrator.models import TaskExecutionContext, TaskStatus
from agent_orchestrator.orchestrator import Orchestrator
from conftest import make_git_repo


def test_sqlite_migration_upgrades_v01_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            repo_path TEXT NOT NULL,
            base_branch TEXT NOT NULL,
            goal TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE tasks (
            task_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            adapter TEXT NOT NULL,
            role TEXT NOT NULL,
            model TEXT,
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
            PRIMARY KEY (run_id, task_id)
        );
        CREATE TABLE task_deps (
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            depends_on_task_id TEXT NOT NULL,
            PRIMARY KEY (run_id, task_id, depends_on_task_id)
        );
        CREATE TABLE task_attempts (
            attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_no INTEGER NOT NULL,
            adapter_name TEXT NOT NULL,
            adapter_version TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            finished_at REAL,
            exit_code INTEGER,
            contract_status TEXT,
            result_json TEXT,
            git_facts_json TEXT,
            scope_violations_json TEXT,
            log_path TEXT
        );
        CREATE TABLE reviews (
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_no INTEGER NOT NULL,
            decision TEXT NOT NULL,
            feedback TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT INTO runs VALUES ('r1', 'D:/repo', 'main', 'goal', 'ACTIVE', 1.0, 2.0);
        INSERT INTO tasks VALUES ('t1', 'r1', 'Title', 'Desc', 'codex', 'worker', NULL, 'REVIEW', '["src/"]', 0, 2, NULL, NULL, NULL, NULL, NULL, 1.0, 2.0);
        INSERT INTO task_attempts (run_id, task_id, attempt_no, adapter_name, adapter_version, started_at, exit_code, contract_status)
        VALUES ('r1', 't1', 1, 'codex', '0.172.0', 1.0, 0, 'VALID');
        """
    )
    conn.commit()
    conn.close()

    db = ProjectDB(db_path)
    with db._connect() as c:
        cols = {row["name"] for row in c.execute("PRAGMA table_info(task_attempts)").fetchall()}
    for expected in (
        "requested_model",
        "resolved_model",
        "command_json",
        "prompt_path",
        "duration_sec",
        "termination_reason",
        "token_usage_json",
        "events_summary_json",
    ):
        assert expected in cols

    latest = db.get_latest_attempt("r1", "t1")
    assert latest is not None
    assert latest["adapter_version"] == "0.172.0"
    assert latest["command_argv"] == []
    assert latest["events_summary"] == []


def test_codex_jsonl_event_parser_and_config_fallback(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.3-codex"\n', encoding="utf-8")

    log1 = tmp_path / "attempt1.log"
    log1.write_text(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "th-1", "model": "o4-mini"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "command_execution", "command": "pytest -q", "exit_code": 0},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 1200, "cached_input_tokens": 400, "output_tokens": 250},
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )
    parsed1 = parse_attempt_log(log1, "codex", requested_model=None, codex_home=codex_home)
    assert parsed1["resolved_model"] == "o4-mini"
    assert parsed1["token_usage"] == {
        "input_tokens": 1200,
        "cached_input_tokens": 400,
        "output_tokens": 250,
    }
    assert len(parsed1["events_summary"]) == 3
    assert "Turn completed" in parsed1["last_progress"]

    # Fallback to config.toml when JSONL has no explicit model field
    log2 = tmp_path / "attempt2.log"
    log2.write_text(json.dumps({"type": "thread.started", "thread_id": "th-2"}) + "\n", encoding="utf-8")
    parsed2 = parse_attempt_log(log2, "codex", requested_model=None, codex_home=codex_home)
    assert parsed2["resolved_model"] == "gpt-5.3-codex (codex config)"


def test_cross_project_runs_and_task_debug_after_cleanup(
    isolated_home: Path, tmp_path: Path
) -> None:
    repo_a = make_git_repo(tmp_path / "repo_a")
    repo_b = make_git_repo(tmp_path / "repo_b")

    orch = Orchestrator(isolated_home)
    plan_a = orch.submit_plan(
        str(repo_a),
        "Goal A",
        [
            {
                "id": "ta",
                "title": "Task A",
                "description": "Edit A",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
                "model": "mock-pro",
            }
        ],
    )
    time.sleep(0.02)
    plan_b = orch.submit_plan(
        str(repo_b),
        "Goal B",
        [
            {
                "id": "tb",
                "title": "Task B",
                "description": "Edit B",
                "scope": ["src/"],
                "depends_on": [],
                "adapter": "mock",
            }
        ],
    )

    orch.set_mock_behavior("tb", {"file": "src/app.py", "content": "def hello():\n    return 'b'\n"})
    orch.dispatch_task(str(repo_b), plan_b["run_id"], "tb", async_mode=False)
    orch.submit_review(str(repo_b), plan_b["run_id"], "tb", "approve", "good")
    orch.cancel_or_cleanup(str(repo_b), plan_b["run_id"], "tb", "cleanup", delete_branch=True)

    runs = orch.list_all_runs()
    assert len(runs) == 2
    assert {r["run_id"] for r in runs} == {plan_a["run_id"], plan_b["run_id"]}

    # Even after worktree cleanup, persisted prompt, command, resolved_model, and logs remain inspectable.
    dbg = orch.get_task_debug(str(repo_b), plan_b["run_id"], "tb")
    assert dbg["task"]["status"] == TaskStatus.APPROVED.value
    assert dbg["selected_attempt"] is not None
    assert "Edit B" in dbg["selected_attempt"]["prompt_text"]
    assert dbg["selected_attempt"]["resolved_model"] == "mock-default"
    assert len(dbg["selected_attempt"]["command_argv"]) >= 2
    assert "stdin_len=" in dbg["selected_attempt"]["log_tail"]


def test_codex_reasoning_effort_args_and_runtime_settings(
    isolated_home: Path, tmp_path: Path
) -> None:
    home = ensure_initialized(isolated_home)
    cfg = load_adapter_config(home, "codex")
    adapter = CodexAdapter(home, cfg)

    ctx = TaskExecutionContext(
        run_id="run-r1",
        task_id="t1",
        worktree_path=tmp_path / "wt",
        prompt="Test prompt",
        schema_path=tmp_path / "wt" / ".orchestrator" / "worker_result.schema.json",
        result_path=tmp_path / "wt" / ".orchestrator" / "result.json",
        log_path=tmp_path / "t1.log",
        model="gpt-6.2-astra",
        reasoning_effort="high",
    )
    args = adapter.build_exec_args(ctx)
    assert "-c" in args
    c_idx = args.index("-c")
    assert args[c_idx + 1] == "model_reasoning_effort=high"
    assert "--model" in args

    orch = Orchestrator(home)
    updated = orch.update_runtime_settings(
        default_model="gpt-6.2-astra",
        default_reasoning_effort="xhigh",
    )
    assert updated["default_model"] == "gpt-6.2-astra"
    assert updated["default_reasoning_effort"] == "xhigh"

    # Verify persistence across fresh Orchestrator instance
    orch2 = Orchestrator(home)
    settings2 = orch2.get_runtime_settings()
    assert settings2["default_model"] == "gpt-6.2-astra"
    assert settings2["default_reasoning_effort"] == "xhigh"
    assert settings2["reasoning_effort_options"] == ["low", "medium", "high", "xhigh"]


def test_mcp_app_resource_metadata_and_interactive_actions(
    isolated_home: Path, temp_repo: Path
) -> None:
    async def _run() -> None:
        env = dict(os.environ)
        env["ORCHESTRATOR_HOME"] = str(isolated_home)
        project_src = str(Path(__file__).resolve().parent.parent / "src")
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{project_src}{os.pathsep}{existing_pp}" if existing_pp else project_src

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_orchestrator.mcp_server"],
            env=env,
        )

        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # 1. Verify UI resource metadata and bundled HTML (< 10 MiB)
                res_list = await session.list_resources()
                uris = {str(r.uri): r for r in res_list.resources}
                assert "ui://orchestrator/board.html" in uris
                assert uris["ui://orchestrator/board.html"].mime_type == "text/html;profile=mcp-app"

                read_res = await session.read_resource("ui://orchestrator/board.html")
                html_text = read_res.contents[0].text
                assert "<html" in html_text.lower()
                assert "智能体编排看板" in html_text
                assert "思考强度" in html_text
                assert "并行执行" in html_text
                assert len(html_text.encode("utf-8")) < 10 * 1024 * 1024

                # 2. Verify tool metadata for entrypoints & app-only visibility
                tools = {t.name: t for t in (await session.list_tools()).tools}
                open_board_meta = tools["orchestrator_open_board"].meta
                assert open_board_meta["ui"]["resourceUri"] == "ui://orchestrator/board.html"
                entrypoints = open_board_meta["com.google.antigravity/ui"]["entrypoints"]
                assert {ep["type"] for ep in entrypoints} == {"aux_pane", "global"}

                for app_tool in (
                    "app_list_runs",
                    "app_get_board_state",
                    "app_get_task_debug",
                    "app_task_action",
                    "app_update_settings",
                ):
                    assert tools[app_tool].meta["ui"]["visibility"] == ["app"]

                # 3. Calling orchestrator_open_board with {} must work cleanly on empty home
                empty_board = await session.call_tool("orchestrator_open_board", {})
                assert empty_board.structured_content is not None
                assert empty_board.structured_content["runs"] == []
                assert "settings" in empty_board.structured_content

                # Update settings via app_update_settings
                set_res = await session.call_tool(
                    "app_update_settings",
                    {"default_model": "gpt-6.2-astra", "default_reasoning_effort": "high"},
                )
                set_payload = set_res.structured_content or json.loads(set_res.content[0].text)
                assert set_payload["ok"] is True
                assert set_payload["settings"]["default_reasoning_effort"] == "high"

                # 4. Submit plan and exercise interactive board tools end-to-end
                plan_res = await session.call_tool(
                    "orchestrator_submit_plan",
                    {
                        "repo_path": str(temp_repo),
                        "goal": "MCP App interactive run",
                        "tasks": [
                            {
                                "id": "t1",
                                "title": "Interactive task",
                                "description": "Modify src/app.py",
                                "scope": ["src/"],
                                "depends_on": [],
                                "adapter": "mock",
                            }
                        ],
                    },
                )
                run_id = json.loads(plan_res.content[0].text)["run_id"]

                board_res = await session.call_tool("orchestrator_open_board", {})
                assert board_res.structured_content["selected_run_id"] == run_id

                # Dispatch from board app tool
                act_disp = await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "dispatch",
                        "model": "mock-fast",
                    },
                )
                disp_payload = act_disp.structured_content or json.loads(act_disp.content[0].text)
                assert disp_payload["ok"] is True

                await session.call_tool(
                    "orchestrator_wait_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1", "timeout_sec": 15},
                )

                dbg_res = await session.call_tool(
                    "app_get_task_debug",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1"},
                )
                dbg_payload = dbg_res.structured_content or json.loads(dbg_res.content[0].text)
                assert dbg_payload["task"]["status"] == "REVIEW"
                assert dbg_payload["selected_attempt"]["resolved_model"] == "mock-fast"
                assert "Modify src/app.py" in dbg_payload["selected_attempt"]["prompt_text"]

                # Request changes -> retry with new model -> approve -> cleanup
                req_chg = await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "request_changes",
                        "feedback": "Please tighten assertions",
                    },
                )
                req_payload = req_chg.structured_content or json.loads(req_chg.content[0].text)
                assert req_payload["result"]["status"] == "READY"

                await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "retry",
                        "model": "mock-pro",
                    },
                )
                await session.call_tool(
                    "orchestrator_wait_task",
                    {"repo_path": str(temp_repo), "run_id": run_id, "task_id": "t1", "timeout_sec": 15},
                )

                app_res = await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "approve",
                        "feedback": "Approved from board",
                    },
                )
                app_payload = app_res.structured_content or json.loads(app_res.content[0].text)
                assert app_payload["result"]["status"] == "APPROVED"

                cl_res = await session.call_tool(
                    "app_task_action",
                    {
                        "repo_path": str(temp_repo),
                        "run_id": run_id,
                        "task_id": "t1",
                        "action": "cleanup",
                        "delete_branch": True,
                    },
                )
                cl_payload = cl_res.structured_content or json.loads(cl_res.content[0].text)
                assert cl_payload["ok"] is True

    asyncio.run(_run())
