"""Configuration, home bootstrapping, and project path resolution."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml


def get_defaults_dir() -> Path:
    """Locate the bundled defaults directory."""
    package_root = Path(__file__).resolve().parent.parent.parent
    candidate = package_root / "defaults"
    if candidate.is_dir():
        return candidate
    prefix_candidate = Path(sys.prefix) / "defaults"
    if prefix_candidate.is_dir():
        return prefix_candidate
    raise FileNotFoundError(f"Could not locate defaults directory at {candidate}")


def get_orchestrator_home() -> Path:
    """Return user-level orchestrator home directory (overridable via ORCHESTRATOR_HOME)."""
    override = os.environ.get("ORCHESTRATOR_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".agent-orchestrator").resolve()


def ensure_initialized(home: Path | None = None, overwrite: bool = False) -> Path:
    """Populate ORCHESTRATOR_HOME with default config, adapters, roles, schemas, and runtime dirs."""
    target = (home or get_orchestrator_home()).resolve()
    defaults_dir = get_defaults_dir()
    target.mkdir(parents=True, exist_ok=True)

    for src in defaults_dir.rglob("*"):
        rel = src.relative_to(defaults_dir)
        dst = target / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if overwrite or not dst.exists():
            shutil.copy2(src, dst)

    (target / "runtime" / "p").mkdir(parents=True, exist_ok=True)
    (target / "runtime" / "logs").mkdir(parents=True, exist_ok=True)
    return target


def load_global_config(home: Path) -> dict[str, Any]:
    """Load global orchestrator config.yaml."""
    cfg_path = home / "config.yaml"
    with cfg_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid global config format in {cfg_path}")
    return data


def save_global_config(home: Path, data: dict[str, Any]) -> None:
    """Persist global orchestrator config.yaml atomically."""
    cfg_path = home / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".yaml.tmp")
    tmp_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    tmp_path.replace(cfg_path)


def load_adapter_config(home: Path, adapter_name: str) -> dict[str, Any]:
    """Load adapter YAML configuration from <home>/adapters/<adapter_name>.yaml."""
    cfg_path = home / "adapters" / f"{adapter_name}.yaml"
    if not cfg_path.is_file():
        return {}
    with cfg_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid adapter config format in {cfg_path}")
    return data


def load_role_prompt(home: Path, role_name: str) -> str:
    """Load role prompt markdown from <home>/roles/<role_name>.md."""
    role_path = home / "roles" / f"{role_name}.md"
    if not role_path.is_file():
        return ""
    return role_path.read_text(encoding="utf-8")


def load_schema(home: Path, schema_name: str) -> dict[str, Any]:
    """Load a JSON schema from <home>/schemas/<schema_name>."""
    schema_path = home / "schemas" / schema_name
    with schema_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def project_hash(repo_path: Path) -> str:
    """Compute a deterministic short 8-char hash for a repository path."""
    resolved = str(repo_path.resolve())
    if os.name == "nt":
        resolved = resolved.lower()
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]


def project_runtime_dir(home: Path, repo_path: Path) -> Path:
    """Return the per-project isolated runtime directory under <home>/runtime/p/<hash>."""
    rt_dir = home / "runtime" / "p" / project_hash(repo_path)
    rt_dir.mkdir(parents=True, exist_ok=True)
    return rt_dir


def load_adapter_cache(home: Path) -> dict[str, Any]:
    """Load cached adapter preflight metadata."""
    cache_path = home / "runtime" / "adapter_cache.json"
    if not cache_path.is_file():
        return {}
    try:
        with cache_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_adapter_cache(home: Path, cache: dict[str, Any]) -> None:
    """Persist adapter preflight metadata atomically."""
    cache_path = home / "runtime" / "adapter_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(cache_path)
