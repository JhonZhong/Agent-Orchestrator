"""Scope normalization, conflict detection, and post-execution violation checks."""

from __future__ import annotations

import os
import re
from functools import lru_cache


_GLOB_CHARS = set("*?[")


def normalize_rel_path(path: str) -> str:
    """Normalize a repository-relative path or pattern to POSIX form."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    cleaned = re.sub(r"/+", "/", cleaned)
    return cleaned


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_CHARS)


def _norm_compare(value: str) -> str:
    return value.lower() if os.name == "nt" else value


@lru_cache(maxsize=512)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a POSIX glob pattern (supporting **) into an anchored regex."""
    norm = _norm_compare(normalize_rel_path(pattern)).rstrip("/")
    if not _has_glob(norm):
        escaped = re.escape(norm)
        return re.compile(rf"^{escaped}(?:/.*)?$")

    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = norm.find("]", i + 1)
            if end == -1:
                parts.append(re.escape(ch))
                i += 1
            else:
                parts.append(norm[i : end + 1])
                i = end + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def path_matches_scope(rel_path: str, scope_patterns: list[str]) -> bool:
    """Return True if rel_path falls inside any declared scope pattern."""
    norm_path = _norm_compare(normalize_rel_path(rel_path))
    if not norm_path:
        return False
    for pat in scope_patterns:
        norm_pat = normalize_rel_path(pat)
        if not norm_pat:
            continue
        if norm_pat in {".", "./", "*", "**", "**/*"}:
            return True
        if _glob_to_regex(norm_pat).match(norm_path):
            return True
    return False


def _static_prefix(pattern: str) -> str:
    """Return the non-glob directory/path prefix of a normalized pattern."""
    norm = _norm_compare(normalize_rel_path(pattern)).rstrip("/")
    segs = norm.split("/")
    prefix_segs: list[str] = []
    for seg in segs:
        if _has_glob(seg):
            break
        prefix_segs.append(seg)
    return "/".join(prefix_segs)


def _literal_extension(pattern: str) -> str | None:
    """Extract a concrete file extension (e.g. '.py') if the pattern fixes one."""
    norm = _norm_compare(normalize_rel_path(pattern)).rstrip("/")
    last = norm.rsplit("/", 1)[-1]
    if "." in last:
        ext = last.rsplit(".", 1)[-1]
        if ext and not _has_glob(ext):
            return f".{ext}"
    return None


def _patterns_conflict(pat_a: str, pat_b: str) -> bool:
    a = _norm_compare(normalize_rel_path(pat_a)).rstrip("/")
    b = _norm_compare(normalize_rel_path(pat_b)).rstrip("/")
    if not a or not b:
        return False
    if a in {".", "*"} or b in {".", "*"}:
        return True

    a_glob = _has_glob(a)
    b_glob = _has_glob(b)

    if not a_glob and not b_glob:
        return a == b or b.startswith(a + "/") or a.startswith(b + "/")

    if not a_glob and b_glob:
        return bool(_glob_to_regex(b).match(a)) or _static_prefix(b).startswith(a + "/") or _static_prefix(b) == a
    if a_glob and not b_glob:
        return bool(_glob_to_regex(a).match(b)) or _static_prefix(a).startswith(b + "/") or _static_prefix(a) == b

    # Both contain globs
    pref_a = _static_prefix(a)
    pref_b = _static_prefix(b)
    if not pref_a or not pref_b:
        ext_a = _literal_extension(a)
        ext_b = _literal_extension(b)
        if ext_a and ext_b and ext_a != ext_b:
            return False
        return True

    prefixes_overlap = (
        pref_a == pref_b
        or pref_a.startswith(pref_b + "/")
        or pref_b.startswith(pref_a + "/")
    )
    if not prefixes_overlap:
        return False

    ext_a = _literal_extension(a)
    ext_b = _literal_extension(b)
    if ext_a and ext_b and ext_a != ext_b and "**" not in a and "**" not in b:
        return False
    return True


def has_scope_conflict(scope_a: list[str], scope_b: list[str]) -> bool:
    """Return True if two tasks' declared scopes potentially overlap."""
    for pa in scope_a:
        for pb in scope_b:
            if _patterns_conflict(pa, pb):
                return True
    return False


def detect_scope_violations(changed_files: list[str], declared_scope: list[str]) -> list[str]:
    """Return sorted changed files that fall outside the declared scope."""
    violations: list[str] = []
    for rel in changed_files:
        norm = normalize_rel_path(rel)
        if not path_matches_scope(norm, declared_scope):
            violations.append(norm)
    return sorted(set(violations))
