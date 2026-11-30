"""Windows-native process tree management, executable resolution, and dual timeouts."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from .models import ProcessRunResult


def resolve_executable(executable: str) -> Path | None:
    """Resolve an executable path, supporting Windows .exe/.cmd/.bat wrappers."""
    raw = executable.strip()
    if not raw:
        return None
    direct = Path(raw).expanduser()
    if direct.is_file():
        return direct.resolve()
    if os.name == "nt" and direct.parent != Path("."):
        for ext in (".exe", ".cmd", ".bat"):
            cand = direct.with_suffix(ext)
            if cand.is_file():
                return cand.resolve()
    found = shutil.which(raw)
    return Path(found).resolve() if found else None


def prepare_command(exe_path: Path, args: list[str]) -> list[str]:
    """Build a Popen command list, wrapping .cmd/.bat shims with cmd.exe on Windows."""
    if os.name == "nt" and exe_path.suffix.lower() in {".cmd", ".bat"}:
        return ["cmd.exe", "/c", str(exe_path), *args]
    return [str(exe_path), *args]


def is_pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive without spawning external tools."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_process_tree(pid: int) -> None:
    """Terminate a process and all its descendants (Win32 kernel32 tree kill on Windows)."""
    if pid <= 0:
        return
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wt

        k32 = ctypes.windll.kernel32
        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_TERMINATE = 0x0001
        INVALID_HANDLE_VALUE = wt.HANDLE(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return

        children: dict[int, list[int]] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if k32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    children.setdefault(int(entry.th32ParentProcessID), []).append(
                        int(entry.th32ProcessID)
                    )
                    if not k32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            k32.CloseHandle(snap)

        order: list[int] = []
        stack = [int(pid)]
        seen: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            order.append(cur)
            stack.extend(children.get(cur, []))

        for target_pid in reversed(order):
            handle = k32.OpenProcess(PROCESS_TERMINATE, False, target_pid)
            if handle:
                try:
                    k32.TerminateProcess(handle, 1)
                finally:
                    k32.CloseHandle(handle)
    else:
        import signal

        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _latest_worktree_mtime(worktree_path: Path, max_entries: int = 1000) -> float:
    """Sample recent file modification times in worktree (ignoring .git) to detect silent edits."""
    latest = 0.0
    if not worktree_path.exists():
        return latest
    count = 0
    for root, dirs, files in os.walk(worktree_path):
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv", "__pycache__"}]
        for fname in files:
            count += 1
            if count > max_entries:
                return latest
            try:
                mtime = (Path(root) / fname).stat().st_mtime
                if mtime > latest:
                    latest = mtime
            except OSError:
                continue
    return latest


def run_process_with_timeouts(
    cmd: list[str],
    cwd: Path,
    stdin_text: str | None,
    log_path: Path,
    wall_timeout_sec: int = 1200,
    idle_timeout_sec: int = 300,
    on_pid: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
    extra_env: dict[str, str] | None = None,
) -> ProcessRunResult:
    """Run a command with stdin prompt delivery, streaming log capture, and wall/idle timeouts."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    start_ts = time.monotonic()
    last_activity_ts = start_ts
    last_wt_mtime = _latest_worktree_mtime(cwd)
    last_wt_scan_ts = start_ts
    activity_lock = threading.Lock()
    tail_lines: deque[str] = deque(maxlen=60)

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=creationflags,
    )

    if on_pid is not None:
        on_pid(proc.pid)

    # Deliver prompt via stdin and close immediately to send EOF and prevent interactive blocking.
    if proc.stdin is not None:
        try:
            if stdin_text:
                proc.stdin.write(stdin_text.encode("utf-8"))
                proc.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _reader() -> None:
        nonlocal last_activity_ts
        assert proc.stdout is not None
        with log_path.open("wb") as log_fh:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                log_fh.write(line)
                log_fh.flush()
                decoded = line.decode("utf-8", errors="replace").rstrip("\r\n")
                with activity_lock:
                    last_activity_ts = time.monotonic()
                    tail_lines.append(decoded)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    termination_reason = "completed"
    poll_interval = 0.25
    while True:
        ret = proc.poll()
        if ret is not None:
            break

        now = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            termination_reason = "cancelled"
            kill_process_tree(proc.pid)
            break

        if wall_timeout_sec > 0 and (now - start_ts) >= wall_timeout_sec:
            termination_reason = "wall_timeout"
            kill_process_tree(proc.pid)
            break

        if idle_timeout_sec > 0:
            # Periodically inspect worktree mtime so silent file edits still count as progress.
            if (now - last_wt_scan_ts) >= 2.0:
                last_wt_scan_ts = now
                cur_mtime = _latest_worktree_mtime(cwd)
                if cur_mtime > last_wt_mtime:
                    last_wt_mtime = cur_mtime
                    with activity_lock:
                        last_activity_ts = now

            with activity_lock:
                idle_for = now - last_activity_ts
            if idle_for >= idle_timeout_sec:
                termination_reason = "idle_timeout"
                kill_process_tree(proc.pid)
                break

        time.sleep(poll_interval)

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass

    reader_thread.join(timeout=3)
    exit_code = proc.returncode if proc.returncode is not None else -1
    duration_sec = round(time.monotonic() - start_ts, 3)

    with activity_lock:
        tail_text = "\n".join(tail_lines)

    return ProcessRunResult(
        exit_code=exit_code,
        termination_reason=termination_reason,
        duration_sec=duration_sec,
        log_tail=tail_text,
        pid=proc.pid,
    )
