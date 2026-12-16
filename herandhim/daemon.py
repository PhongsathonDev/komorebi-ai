"""
Daemon process lifecycle manager for HerAndHim.

Handles starting the agent as a background process, writing a PID file,
stopping via SIGTERM, and querying status.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config

# ── Paths (resolved at call time so HERANDHIM_HOME swaps stay isolated) ──────

def _herandhim_dir() -> Path:
    return Path(config.HERANDHIM_HOME)


def _pid_file() -> Path:
    return _herandhim_dir() / "herandhim.pid"


def _log_file() -> Path:
    return _herandhim_dir() / "daemon.log"


def _meta_file() -> Path:
    return _herandhim_dir() / "daemon.meta.json"


def __getattr__(name: str) -> Path:
    if name == "HERANDHIM_DIR":
        return _herandhim_dir()
    if name == "PID_FILE":
        return _pid_file()
    if name == "LOG_FILE":
        return _log_file()
    if name == "META_FILE":
        return _meta_file()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _ensure_dir() -> None:
    _herandhim_dir().mkdir(parents=True, exist_ok=True)


# ── Public API ───────────────────────────────────────────────────────────────

def start_daemon(
    config_path: str | None = None,
) -> None:
    """Start HerAndHim as a background daemon.

    Spawns a detached subprocess running ``herandhim start --foreground``
    and writes its PID to ``~/.herandhim/herandhim.pid``.
    """
    pid = read_pid()
    if pid and _is_alive(pid):
        port = _read_meta().get("port", 7788)
        print(f"[HerAndHim] Already running (PID {pid}).")
        print(f"[HerAndHim] Dashboard: http://localhost:{port}")
        return

    _ensure_dir()

    cmd = [sys.executable, "-m", "herandhim", "start", "--foreground"]
    if config_path:
        cmd += ["--config", config_path]

    log_path = _log_file()
    log_handle = open(log_path, "a", encoding="utf-8")
    log_handle.write(f"\n{'='*60}\n")
    log_handle.write(f"Starting HerAndHim daemon at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    log_handle.write(f"Command: {' '.join(cmd)}\n")
    log_handle.write(f"{'='*60}\n")
    log_handle.flush()

    home = str(config.HERANDHIM_HOME)
    os.makedirs(home, exist_ok=True)

    popen_kwargs: dict = {
        "stdout": log_handle,
        "stderr": subprocess.STDOUT,
        "cwd": home,
    }
    if os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | new_group
        popen_kwargs["stdin"] = subprocess.DEVNULL
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    log_handle.close()

    _write_pid(proc.pid)

    port = config.get_int("web", "port", default=7788)
    _write_meta({
        "pid": proc.pid,
        "port": port,
        "cwd": home,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config_path": config_path,
    })

    # Brief pause to check the process didn't immediately crash
    time.sleep(1.0)
    if proc.poll() is not None:
        print(f"[HerAndHim] Daemon failed to start (exit code {proc.returncode}).")
        print(f"[HerAndHim] Check logs: {log_path}")
        _cleanup_pid()
        return

    print(f"[HerAndHim] Daemon started (PID {proc.pid}).")
    print(f"[HerAndHim] Dashboard: http://localhost:{port}")
    print(f"[HerAndHim] Logs: {log_path}")


def stop_daemon() -> None:
    """Stop the running HerAndHim daemon."""
    pid = read_pid()
    if not pid:
        print("[HerAndHim] No daemon is running.")
        return

    if not _is_alive(pid):
        print(f"[HerAndHim] Stale PID file (process {pid} not found). Cleaning up.")
        _cleanup_pid()
        return

    print(f"[HerAndHim] Stopping daemon (PID {pid})...", end=" ", flush=True)
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        if not _is_alive(pid):
            print("already stopped.")
            _cleanup_pid()
            return

    # Wait up to 10 seconds for graceful shutdown
    for _ in range(20):
        time.sleep(0.5)
        if not _is_alive(pid):
            break

    if _is_alive(pid):
        print("forcing...", end=" ", flush=True)
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=10,
                )
            except OSError:
                pass
        else:
            force_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
            try:
                os.kill(pid, force_sig)
            except (ProcessLookupError, OSError):
                pass
        time.sleep(0.5)

    _cleanup_pid()
    print("stopped.")


def daemon_status() -> dict | None:
    """Check daemon status.  Returns metadata dict or None."""
    pid = read_pid()
    if not pid:
        return None

    if not _is_alive(pid):
        _cleanup_pid()
        return None

    meta = _read_meta()
    meta["pid"] = pid
    meta["alive"] = True

    started = meta.get("started_at", "")
    if started:
        try:
            from datetime import datetime
            start_dt = datetime.strptime(started, "%Y-%m-%d %H:%M:%S")
            uptime_sec = int((datetime.now() - start_dt).total_seconds())
            hours, remainder = divmod(uptime_sec, 3600)
            minutes, seconds = divmod(remainder, 60)
            meta["uptime"] = f"{hours}h {minutes}m {seconds}s"
        except Exception:
            meta["uptime"] = "unknown"

    return meta


def print_status() -> None:
    """Print daemon status to stdout."""
    status = daemon_status()
    if not status:
        print("[HerAndHim] No daemon is running.")
        return

    print("[HerAndHim] Daemon Status")
    print(f"  PID      : {status['pid']}")
    print(f"  Uptime   : {status.get('uptime', 'unknown')}")
    print(f"  Port     : {status.get('port', '?')}")
    print(f"  CWD      : {status.get('cwd', '?')}")
    print(f"  Started  : {status.get('started_at', '?')}")
    channels = status.get("channels", [])
    if channels:
        print(f"  Channels : {', '.join(channels)}")
    print(f"  Dashboard: http://localhost:{status.get('port', 7788)}")
    print(f"  Logs     : {_log_file()}")


# ── Internal helpers ─────────────────────────────────────────────────────────

def read_pid() -> int | None:
    try:
        return int(_pid_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def _write_pid(pid: int) -> None:
    _ensure_dir()
    _pid_file().write_text(str(pid) + "\n")


def _cleanup_pid() -> None:
    _pid_file().unlink(missing_ok=True)
    _meta_file().unlink(missing_ok=True)


def _write_meta(meta: dict) -> None:
    _ensure_dir()
    _meta_file().write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _read_meta() -> dict:
    try:
        return json.loads(_meta_file().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return ctypes.GetLastError() == 5  # ERROR_ACCESS_DENIED => alive
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def install_windows_service(task_name: str = "HerAndHim", config_path: str | None = None) -> tuple[bool, str]:
    from .windows_service import install_service
    return install_service(task_name=task_name, config_path=config_path)


def uninstall_windows_service(task_name: str = "HerAndHim") -> tuple[bool, str]:
    from .windows_service import uninstall_service
    return uninstall_service(task_name=task_name)


def windows_service_status(task_name: str = "HerAndHim") -> dict:
    from .windows_service import service_status
    return service_status(task_name=task_name)
