"""Three-layer contract verification and PARTIAL_CONTRACT fallback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema

from .models import ContractReport, ContractStatus, GitFacts, RawExecutionOutput


def evaluate_contract(
    raw_output: RawExecutionOutput,
    git_facts: GitFacts,
    result_path: Path,
    schema: dict[str, Any],
) -> ContractReport:
    """Evaluate Layer-1 hard facts, Layer-2 structured JSON schema, and Layer-3 fallback."""
    proc = raw_output.process_result
    errors: list[str] = []
    parsed_result: dict[str, Any] | None = None

    if result_path.is_file():
        try:
            raw_text = result_path.read_text(encoding="utf-8")
            candidate = json.loads(raw_text)
            jsonschema.validate(instance=candidate, schema=schema)
            parsed_result = candidate
            notes = "Result JSON validated against worker_result schema."
            if git_facts.scope_violations:
                notes += f" Scope violations detected: {', '.join(git_facts.scope_violations)}."
            return ContractReport(
                status=ContractStatus.VALID,
                result=parsed_result,
                errors=[],
                notes=notes,
            )
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in {result_path.name}: {exc}")
        except jsonschema.ValidationError as exc:
            errors.append(f"Schema validation failed: {exc.message}")
    else:
        errors.append(f"Result file not found: {result_path}")

    has_real_changes = git_facts.commit_count > 0 or len(git_facts.changed_files) > 0
    if proc.exit_code == 0 and proc.termination_reason == "completed" and has_real_changes:
        return ContractReport(
            status=ContractStatus.PARTIAL_CONTRACT,
            result=None,
            errors=errors,
            notes=(
                "Worker exited cleanly with repository changes, but structured result JSON "
                "was missing or invalid. Proceeding to REVIEW using Layer-1 Git hard facts."
            ),
        )

    status = ContractStatus.INVALID if result_path.is_file() else ContractStatus.MISSING
    return ContractReport(
        status=status,
        result=None,
        errors=errors,
        notes=(
            f"Worker terminated with exit_code={proc.exit_code}, "
            f"reason={proc.termination_reason}; contract not satisfied."
        ),
    )
