"""Core data models and enums for the Local Agent Orchestrator."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    REVIEW = "REVIEW"
    APPROVED = "APPROVED"
    INTEGRATING = "INTEGRATING"
    MERGED = "MERGED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    NEEDS_HUMAN = "NEEDS_HUMAN"


class RunStatus(str, Enum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    NEEDS_HUMAN = "NEEDS_HUMAN"


class ContractStatus(str, Enum):
    VALID = "VALID"
    PARTIAL_CONTRACT = "PARTIAL_CONTRACT"
    MISSING = "MISSING"
    INVALID = "INVALID"


@dataclass(frozen=True)
class AdapterCapabilities:
    """Declares what features a coding-agent adapter natively supports."""

    supports_output_schema: bool = False
    supports_max_turns: bool = False
    supports_rpc: bool = False
    supports_resume: bool = False
    respects_cwd_sandbox: bool = True


@dataclass
class PreflightResult:
    """Result of probing an adapter binary, version, and required CLI flags."""

    ok: bool
    adapter_name: str
    status: str
    version: str = ""
    executable: str = ""
    details: str = ""
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "adapter_name": self.adapter_name,
            "status": self.status,
            "version": self.version,
            "executable": self.executable,
            "details": self.details,
            "cached": self.cached,
        }


@dataclass
class GitFacts:
    """Layer-1 objective facts collected directly from Git."""

    head_sha: str
    commit_count: int
    is_dirty: bool
    changed_files: list[str]
    diff_stat: str
    scope_violations: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "head_sha": self.head_sha,
            "commit_count": self.commit_count,
            "is_dirty": self.is_dirty,
            "changed_files": self.changed_files,
            "diff_stat": self.diff_stat,
            "scope_violations": self.scope_violations,
        }


@dataclass
class ContractReport:
    """Three-layer contract evaluation output."""

    status: ContractStatus
    result: dict[str, Any] | None
    errors: list[str]
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "result": self.result,
            "errors": self.errors,
            "notes": self.notes,
        }


@dataclass
class ProcessRunResult:
    """Outcome from running an external process with dual timeouts."""

    exit_code: int
    termination_reason: str
    duration_sec: float
    log_tail: str
    pid: int | None = None


@dataclass
class TaskExecutionContext:
    """Normalized execution context passed to any AgentAdapter."""

    run_id: str
    task_id: str
    worktree_path: Path
    prompt: str
    schema_path: Path
    result_path: Path
    log_path: Path
    model: str | None = None
    reasoning_effort: str | None = None
    wall_timeout_sec: int = 1200
    idle_timeout_sec: int = 300
    on_pid: Callable[[int], None] | None = None
    cancel_event: threading.Event | None = None
    sandbox_override: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    mock_behavior: dict[str, Any] = field(default_factory=dict)


@dataclass
class RawExecutionOutput:
    """Raw outcome returned by an adapter before contract evaluation."""

    process_result: ProcessRunResult
    adapter_name: str
    adapter_version: str
    command_argv: list[str] = field(default_factory=list)
    resolved_model: str = ""


@dataclass
class IntegrationOutcome:
    """Result of merging a task branch into the run's integration branch and running tests."""

    status: str  # MERGED | CONFLICT | TEST_FAILED | ERROR
    source_branch: str
    target_branch: str
    pre_merge_sha: str = ""
    merged_sha: str = ""
    conflict_files: list[str] = field(default_factory=list)
    test_results: list[dict[str, Any]] = field(default_factory=list)
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source_branch": self.source_branch,
            "target_branch": self.target_branch,
            "pre_merge_sha": self.pre_merge_sha,
            "merged_sha": self.merged_sha,
            "conflict_files": self.conflict_files,
            "test_results": self.test_results,
            "error_message": self.error_message,
        }
