"""Lightweight log/JSONL parser and Codex config model resolver for task observability."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any


def resolve_codex_defaults(codex_home: Path | None = None) -> dict[str, str | None]:
    """Read default model and model_reasoning_effort from $CODEX_HOME/config.toml or ~/.codex/config.toml."""
    base = codex_home
    if base is None:
        env_home = os.environ.get("CODEX_HOME", "").strip()
        base = Path(env_home).expanduser() if env_home else (Path.home() / ".codex")

    cfg_path = base / "config.toml"
    out: dict[str, str | None] = {"model": None, "reasoning_effort": None}
    if not cfg_path.is_file():
        return out
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        model = data.get("model")
        if isinstance(model, str) and model.strip():
            out["model"] = model.strip()
        effort = data.get("model_reasoning_effort")
        if isinstance(effort, str) and effort.strip():
            out["reasoning_effort"] = effort.strip()
    except (OSError, tomllib.TOMLDecodeError):
        return out
    return out


def resolve_codex_default_model(codex_home: Path | None = None) -> str | None:
    """Read the default model from $CODEX_HOME/config.toml or ~/.codex/config.toml."""
    return resolve_codex_defaults(codex_home=codex_home).get("model")


def _extract_model_from_obj(obj: dict[str, Any]) -> str | None:
    for key in ("model", "model_name", "model_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("msg", "session", "payload", "thread", "turn", "response"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_model_from_obj(nested)
            if found:
                return found
    return None


def _extract_usage_from_obj(obj: dict[str, Any]) -> dict[str, int] | None:
    usage = obj.get("usage")
    if isinstance(usage, dict):
        inp = usage.get("input_tokens")
        cached = usage.get("cached_input_tokens")
        out = usage.get("output_tokens")
        if any(isinstance(v, (int, float)) for v in (inp, cached, out)):
            return {
                "input_tokens": int(inp or 0),
                "cached_input_tokens": int(cached or 0),
                "output_tokens": int(out or 0),
            }
    for nested_key in ("turn", "response", "payload"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_usage_from_obj(nested)
            if found:
                return found
    return None


def _summarize_event(obj: dict[str, Any]) -> tuple[str, str] | None:
    ev_type = str(obj.get("type") or "").strip()
    if not ev_type:
        return None

    if ev_type == "thread.started":
        tid = obj.get("thread_id") or obj.get("id") or ""
        return ev_type, f"Session started ({tid})" if tid else "Session started"

    if ev_type in {"turn.started", "turn.completed"}:
        usage = _extract_usage_from_obj(obj)
        if usage:
            return (
                ev_type,
                f"Turn completed (in={usage['input_tokens']}, cached={usage['cached_input_tokens']}, out={usage['output_tokens']})",
            )
        return ev_type, ev_type.replace(".", " ").title()

    if ev_type in {"item.started", "item.completed"}:
        item = obj.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype == "command_execution":
                cmd = str(item.get("command") or "")[:120]
                status = item.get("status") or ("ok" if item.get("exit_code") == 0 else "")
                return f"{ev_type}:{itype}", f"$ {cmd}" + (f" [{status}]" if status else "")
            if itype == "file_change":
                changes = item.get("changes") or []
                if isinstance(changes, list) and changes:
                    paths = ", ".join(str(c.get("path", c)) for c in changes[:4] if isinstance(c, dict))
                    return f"{ev_type}:{itype}", f"Files: {paths}"
                return f"{ev_type}:{itype}", "File changes applied"
            if itype in {"agent_message", "reasoning"}:
                text = str(item.get("text") or "").strip().replace("\n", " ")[:160]
                if text:
                    return f"{ev_type}:{itype}", text
            return f"{ev_type}:{itype or 'item'}", str(item.get("status") or itype or ev_type)

    if ev_type == "error":
        msg = obj.get("message") or obj.get("error") or str(obj)
        return "error", str(msg)[:180]

    msg_field = obj.get("message") or obj.get("status")
    if isinstance(msg_field, str) and msg_field.strip():
        return ev_type, msg_field.strip()[:160]
    return ev_type, ev_type


def parse_attempt_log(
    log_path: Path | None,
    adapter_name: str,
    requested_model: str | None = None,
    codex_home: Path | None = None,
) -> dict[str, Any]:
    """Parse worker log / JSONL events for resolved_model, token_usage, timeline, and last_progress."""
    found_model: str | None = None
    total_usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    saw_usage = False
    events_summary: list[dict[str, str]] = []
    last_plain_line = ""

    if log_path is not None and log_path.is_file():
        try:
            raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []

        for raw in raw_lines:
            line = raw.strip()
            if not line:
                continue
            if not line.startswith("{"):
                last_plain_line = line[:200]
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                last_plain_line = line[:200]
                continue
            if not isinstance(obj, dict):
                continue

            if found_model is None:
                found_model = _extract_model_from_obj(obj)

            usage = _extract_usage_from_obj(obj)
            if usage is not None:
                saw_usage = True
                total_usage["input_tokens"] += usage["input_tokens"]
                total_usage["cached_input_tokens"] += usage["cached_input_tokens"]
                total_usage["output_tokens"] += usage["output_tokens"]

            summarized = _summarize_event(obj)
            if summarized is not None:
                ev_type, summary_text = summarized
                if len(events_summary) < 40:
                    events_summary.append({"type": ev_type, "summary": summary_text})
                else:
                    events_summary = [*events_summary[1:], {"type": ev_type, "summary": summary_text}]

    if found_model:
        resolved_model = found_model
    elif requested_model and requested_model.strip():
        resolved_model = requested_model.strip()
    elif adapter_name == "codex":
        cfg_model = resolve_codex_default_model(codex_home=codex_home)
        resolved_model = f"{cfg_model} (codex config)" if cfg_model else "default (codex)"
    else:
        resolved_model = f"default ({adapter_name})"

    last_progress = ""
    if events_summary:
        last_progress = events_summary[-1]["summary"][:200]
    elif last_plain_line:
        last_progress = last_plain_line[:200]

    return {
        "resolved_model": resolved_model,
        "token_usage": total_usage if saw_usage else None,
        "events_summary": events_summary,
        "last_progress": last_progress,
    }
