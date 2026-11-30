"""Tests for CodexAdapter YAML command assembly and version-triggered preflight probing."""

from __future__ import annotations

import json
from pathlib import Path

from agent_orchestrator.adapters.codex import CodexAdapter
from agent_orchestrator.config import ensure_initialized, load_adapter_config
from agent_orchestrator.models import TaskExecutionContext


def _write_fake_codex_cmd(path: Path, version: str, help_flags: str) -> None:
    script = f"""@echo off
if "%~1"=="--version" (
  echo {version}
  exit /b 0
)
if "%~1"=="exec" if "%~2"=="--help" (
  echo Usage: codex exec [OPTIONS] [PROMPT]
  echo Options: {help_flags}
  exit /b 0
)
echo Unexpected args %* 1>&2
exit /b 1
"""
    path.write_text(script, encoding="utf-8")


def test_codex_preflight_version_cache_and_broken_flag_detection(
    isolated_home: Path, tmp_path: Path
) -> None:
    home = ensure_initialized(isolated_home)
    fake_cmd = tmp_path / "codex.cmd"
    _write_fake_codex_cmd(
        fake_cmd,
        version="codex-cli 0.172.0",
        help_flags="--cd --sandbox --ephemeral --output-schema --output-last-message",
    )

    cfg = load_adapter_config(home, "codex")
    cfg["executable"] = str(fake_cmd)
    adapter = CodexAdapter(home, cfg)

    # First probe verifies help tokens and caches result.
    pf1 = adapter.preflight(force=False)
    assert pf1.ok is True
    assert pf1.cached is False
    assert pf1.version == "codex-cli 0.172.0"

    # Second probe hits version cache.
    pf2 = adapter.preflight(force=False)
    assert pf2.ok is True
    assert pf2.cached is True

    # Simulate an upgrade that removed --output-schema -> cache invalidated & ADAPTER_BROKEN raised.
    _write_fake_codex_cmd(
        fake_cmd,
        version="codex-cli 0.173.0",
        help_flags="--cd --sandbox --ephemeral --output-last-message",
    )
    pf3 = adapter.preflight(force=False)
    assert pf3.ok is False
    assert pf3.status == "ADAPTER_BROKEN"
    assert "--output-schema" in pf3.details


def test_codex_build_exec_args_template(isolated_home: Path, tmp_path: Path) -> None:
    home = ensure_initialized(isolated_home)
    cfg = load_adapter_config(home, "codex")
    adapter = CodexAdapter(home, cfg)

    ctx = TaskExecutionContext(
        run_id="run-1",
        task_id="t1",
        worktree_path=tmp_path / "wt",
        prompt="Long prompt",
        schema_path=tmp_path / "wt" / ".orchestrator" / "worker_result.schema.json",
        result_path=tmp_path / "wt" / ".orchestrator" / "result.json",
        log_path=tmp_path / "t1.log",
        model="gpt-5-codex",
    )
    args = adapter.build_exec_args(ctx)
    assert args[0:3] == ["exec", "--model", "gpt-5-codex"]
    assert "--cd" in args
    assert "--output-schema" in args
    assert "--output-last-message" in args
    assert args[-1] == "-"
    # Prompt must NEVER be injected into argv.
    assert "Long prompt" not in args
