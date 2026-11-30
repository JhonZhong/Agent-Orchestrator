"""Tests for scope conflict/violation logic and three-layer contract verification."""

from __future__ import annotations

import json
from pathlib import Path

from agent_orchestrator.config import ensure_initialized, load_schema
from agent_orchestrator.contract import evaluate_contract
from agent_orchestrator.models import ContractStatus, GitFacts, ProcessRunResult, RawExecutionOutput
from agent_orchestrator.scope import detect_scope_violations, has_scope_conflict, path_matches_scope


def test_scope_matching_and_conflict_detection() -> None:
    assert path_matches_scope("src/auth/login.py", ["src/auth/"])
    assert path_matches_scope("src\\auth\\sub\\token.py", ["src/auth/**/*.py"])
    assert not path_matches_scope("src/billing/invoice.py", ["src/auth/"])

    assert has_scope_conflict(["src/auth/"], ["src/auth/login.py"])
    assert has_scope_conflict(["src/**/*.py"], ["src/core/db.py"])
    assert not has_scope_conflict(["src/auth/"], ["src/billing/"])
    assert not has_scope_conflict(["src/*.py"], ["src/*.md"])

    violations = detect_scope_violations(
        ["src/auth/login.py", "package.json", "docs/readme.md"],
        ["src/auth/"],
    )
    assert violations == ["docs/readme.md", "package.json"]


def test_three_layer_contract_evaluation(isolated_home: Path, tmp_path: Path) -> None:
    home = ensure_initialized(isolated_home)
    schema = load_schema(home, "worker_result.schema.json")
    result_path = tmp_path / "result.json"

    facts_with_changes = GitFacts(
        head_sha="abc123",
        commit_count=1,
        is_dirty=False,
        changed_files=["src/app.py"],
        diff_stat="1 file changed",
        scope_violations=[],
    )
    ok_raw = RawExecutionOutput(
        process_result=ProcessRunResult(0, "completed", 1.2, "done"),
        adapter_name="mock",
        adapter_version="0.1",
    )

    # 1. Missing result JSON with clean exit + real commits -> PARTIAL_CONTRACT
    report_partial = evaluate_contract(ok_raw, facts_with_changes, result_path, schema)
    assert report_partial.status == ContractStatus.PARTIAL_CONTRACT

    # 2. Invalid JSON with non-zero exit -> INVALID
    result_path.write_text('{"status": "completed"}', encoding="utf-8")
    fail_raw = RawExecutionOutput(
        process_result=ProcessRunResult(1, "completed", 1.0, "err"),
        adapter_name="mock",
        adapter_version="0.1",
    )
    report_invalid = evaluate_contract(fail_raw, facts_with_changes, result_path, schema)
    assert report_invalid.status == ContractStatus.INVALID

    # 3. Valid schema-compliant JSON -> VALID
    result_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "summary": "Updated app.py",
                "files_changed": ["src/app.py"],
                "tests_run": [{"command": "pytest", "passed": True, "notes": "ok"}],
                "known_risks": [],
                "follow_up_notes": "",
            }
        ),
        encoding="utf-8",
    )
    report_valid = evaluate_contract(ok_raw, facts_with_changes, result_path, schema)
    assert report_valid.status == ContractStatus.VALID
    assert report_valid.result is not None
