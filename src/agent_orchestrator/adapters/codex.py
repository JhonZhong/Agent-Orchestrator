"""Codex CLI adapter driven by external YAML configuration and version-cached preflight."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import load_adapter_cache, save_adapter_cache
from ..event_parser import parse_attempt_log
from ..models import (
    AdapterCapabilities,
    PreflightResult,
    RawExecutionOutput,
    TaskExecutionContext,
)
from ..windows_proc import prepare_command, resolve_executable, run_process_with_timeouts
from .base import AgentAdapter


class CodexAdapter(AgentAdapter):
    """Adapter for OpenAI Codex CLI (`codex exec`)."""

    name = "codex"
    capabilities = AdapterCapabilities(
        supports_output_schema=True,
        supports_max_turns=False,
        supports_rpc=False,
        supports_resume=True,
        respects_cwd_sandbox=True,
    )

    def __init__(self, home: Path, config: dict[str, Any]) -> None:
        self.home = home
        self.config = config

    def _executable_setting(self) -> str:
        return str(self.config.get("executable") or "codex")

    def preflight(self, force: bool = False) -> PreflightResult:
        exe_setting = self._executable_setting()
        exe_path = resolve_executable(exe_setting)
        if exe_path is None:
            return PreflightResult(
                ok=False,
                adapter_name=self.name,
                status="BINARY_NOT_FOUND",
                executable=exe_setting,
                details=f"Could not find codex executable: {exe_setting}",
            )

        version_args = [str(a) for a in (self.config.get("version_args") or ["--version"])]
        try:
            ver_proc = subprocess.run(
                prepare_command(exe_path, version_args),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except OSError as exc:
            return PreflightResult(
                ok=False,
                adapter_name=self.name,
                status="EXECUTION_ERROR",
                executable=str(exe_path),
                details=str(exc),
            )

        if ver_proc.returncode != 0:
            return PreflightResult(
                ok=False,
                adapter_name=self.name,
                status="VERSION_CHECK_FAILED",
                executable=str(exe_path),
                details=(ver_proc.stderr or ver_proc.stdout).strip(),
            )

        version_str = (ver_proc.stdout or ver_proc.stderr).strip().splitlines()[0].strip()
        cache = load_adapter_cache(self.home)
        cached_entry = cache.get(self.name, {})
        if (
            not force
            and isinstance(cached_entry, dict)
            and cached_entry.get("version") == version_str
            and cached_entry.get("executable") == str(exe_path)
            and cached_entry.get("ok") is True
        ):
            return PreflightResult(
                ok=True,
                adapter_name=self.name,
                status="OK",
                version=version_str,
                executable=str(exe_path),
                details="Cached preflight match for current version.",
                cached=True,
            )

        help_args = [str(a) for a in (self.config.get("help_probe_args") or ["exec", "--help"])]
        help_proc = subprocess.run(
            prepare_command(exe_path, help_args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        help_text = f"{help_proc.stdout}\n{help_proc.stderr}"
        required_tokens = [str(t) for t in (self.config.get("required_help_tokens") or [])]
        missing_tokens = [tok for tok in required_tokens if tok not in help_text]

        if help_proc.returncode != 0 or missing_tokens:
            cache[self.name] = {
                "version": version_str,
                "executable": str(exe_path),
                "ok": False,
                "missing_tokens": missing_tokens,
            }
            save_adapter_cache(self.home, cache)
            return PreflightResult(
                ok=False,
                adapter_name=self.name,
                status="ADAPTER_BROKEN",
                version=version_str,
                executable=str(exe_path),
                details=f"Missing required CLI flags in help output: {missing_tokens}",
            )

        cache[self.name] = {
            "version": version_str,
            "executable": str(exe_path),
            "ok": True,
        }
        save_adapter_cache(self.home, cache)
        return PreflightResult(
            ok=True,
            adapter_name=self.name,
            status="OK",
            version=version_str,
            executable=str(exe_path),
            details="Version and CLI help tokens verified.",
            cached=False,
        )

    def build_exec_args(self, ctx: TaskExecutionContext) -> list[str]:
        """Render exec arguments from YAML template without embedding the prompt string."""
        template = self.config.get("exec_args_template") or [
            "exec",
            "--cd",
            "{worktree_path}",
            "--sandbox",
            "workspace-write",
            "--ephemeral",
            "--color",
            "never",
            "--json",
            "--output-schema",
            "{schema_path}",
            "--output-last-message",
            "{result_path}",
            "-",
        ]
        substitutions = {
            "worktree_path": str(ctx.worktree_path),
            "schema_path": str(ctx.schema_path),
            "result_path": str(ctx.result_path),
        }
        args: list[str] = []
        for token in template:
            rendered = str(token).format(**substitutions)
            args.append(rendered)

        model_flag = str(self.config.get("optional_model_flag") or "--model")
        if ctx.model:
            # Insert optional --model right after the subcommand ("exec").
            insert_at = 1 if args and args[0] == "exec" else 0
            args[insert_at:insert_at] = [model_flag, ctx.model]

        reasoning_key = str(self.config.get("optional_reasoning_config_key") or "model_reasoning_effort")
        if ctx.reasoning_effort:
            insert_at = 1 if args and args[0] == "exec" else 0
            args[insert_at:insert_at] = ["-c", f"{reasoning_key}={ctx.reasoning_effort}"]

        if ctx.sandbox_override:
            for idx, tok in enumerate(args):
                if tok == "--sandbox" and idx + 1 < len(args):
                    args[idx + 1] = ctx.sandbox_override
                    break
        return args

    def build_command(self, ctx: TaskExecutionContext, exe_path: Path | None = None) -> list[str]:
        """Build full argv list for Codex execution."""
        resolved_exe = exe_path or resolve_executable(self._executable_setting())
        args = self.build_exec_args(ctx)
        if resolved_exe is None:
            return [self._executable_setting(), *args]
        return prepare_command(resolved_exe, args)

    def run(self, ctx: TaskExecutionContext) -> RawExecutionOutput:
        pf = self.preflight(force=False)
        if not pf.ok:
            raise RuntimeError(f"Adapter preflight failed ({pf.status}): {pf.details}")

        exe_path = Path(pf.executable)
        orch_dir = ctx.worktree_path / ".orchestrator"
        orch_dir.mkdir(parents=True, exist_ok=True)
        (orch_dir / "prompt.md").write_text(ctx.prompt, encoding="utf-8")

        if not ctx.schema_path.is_file():
            default_schema = self.home / "schemas" / "worker_result.schema.json"
            if default_schema.is_file():
                shutil.copy2(default_schema, ctx.schema_path)

        cmd = self.build_command(ctx, exe_path=exe_path)
        wall_timeout = int(self.config.get("wall_timeout_sec") or ctx.wall_timeout_sec)
        idle_timeout = int(self.config.get("idle_timeout_sec") or ctx.idle_timeout_sec)

        proc_res = run_process_with_timeouts(
            cmd=cmd,
            cwd=ctx.worktree_path,
            stdin_text=ctx.prompt,
            log_path=ctx.log_path,
            wall_timeout_sec=wall_timeout,
            idle_timeout_sec=idle_timeout,
            on_pid=ctx.on_pid,
            cancel_event=ctx.cancel_event,
            extra_env=ctx.extra_env,
        )
        parsed = parse_attempt_log(ctx.log_path, self.name, requested_model=ctx.model)
        return RawExecutionOutput(
            process_result=proc_res,
            adapter_name=self.name,
            adapter_version=pf.version,
            command_argv=cmd,
            resolved_model=str(parsed.get("resolved_model") or ""),
        )
