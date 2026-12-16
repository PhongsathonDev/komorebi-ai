"""Verification harness for Komorebi AI (HerAndHim fork).

Stdlib-only helper that launches isolated instances of Komorebi AI with a
disposable HERANDHIM_HOME, checks health via ``doctor``, drives HTTP APIs and
CLI subcommands with proof capture, and tears down only the processes it
spawned without touching ``.verification-evidence/``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# scripts/ -> verify-komorebi/ -> skills/ -> .cursor/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[4]
STATE_DIR = REPO_ROOT / ".verification-state"


def _resolve_python() -> str:
    """Prefer repo-local .venv python, falling back to sys.executable."""
    candidates = [
        REPO_ROOT / ".venv" / "Scripts" / "python.exe",
        REPO_ROOT / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
        )
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid_tree(pid: int) -> None:
    if not _pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T"],
            capture_output=True,
            text=True,
        )
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.25)
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
        )
        return

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.25)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _state_path(run_id: str) -> Path:
    return STATE_DIR / f"{run_id}.json"


def _latest_path() -> Path:
    return STATE_DIR / "latest.json"


def _load_state(run_id: str | None) -> dict[str, Any]:
    if run_id:
        p = _state_path(run_id)
    else:
        p = _latest_path()
    if not p.is_file():
        label = run_id or "latest"
        raise SystemExit(f"Verification state not found for run '{label}' ({p}). Run `launch` first.")
    return json.loads(p.read_text(encoding="utf-8"))


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(state, indent=2, ensure_ascii=False)
    _state_path(state["run_id"]).write_text(blob, encoding="utf-8")
    _latest_path().write_text(blob, encoding="utf-8")


def _http_request(
    method: str,
    url: str,
    *,
    body_obj: Any = None,
    token: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, Any]:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if body_obj is not None:
        data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)

    try:
        parsed = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        parsed = raw
    return status, parsed


def _tail_file(path: Path, lines: int = 40) -> str:
    if not path.is_file():
        return "(no log file)"
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def cmd_launch(args: argparse.Namespace) -> int:
    run_id = args.run_id or f"run-{int(time.time())}"
    if _state_path(run_id).is_file():
        existing = json.loads(_state_path(run_id).read_text(encoding="utf-8"))
        if _pid_alive(int(existing.get("pid", 0))):
            raise SystemExit(
                f"Run '{run_id}' already active (PID {existing['pid']}). "
                "Run `cleanup` first or choose a new --run-id."
            )

    port = args.port or _pick_free_port()
    token = args.token or ""
    home_dir = Path(tempfile.gettempdir()) / f"komorebi-verify-{run_id}"
    if home_dir.exists():
        shutil.rmtree(home_dir, ignore_errors=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    log_path = home_dir / "server.log"

    python_exe = _resolve_python()
    env = os.environ.copy()
    env["HERANDHIM_HOME"] = str(home_dir)
    env["HERANDHIM_WEB_HOST"] = "127.0.0.1"
    env["HERANDHIM_WEB_PORT"] = str(port)
    env["HERANDHIM_BOTS_DISABLED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if token:
        env["HERANDHIM_WEB_ACCESS_TOKEN"] = token
    else:
        env.pop("HERANDHIM_WEB_ACCESS_TOKEN", None)

    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [python_exe, "-m", "herandhim", "start", "--foreground"],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
        start_new_session=(os.name != "nt"),
    )
    if proc.stdin is not None:
        proc.stdin.close()
    log_file.close()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30.0
    ready = False
    last_err = ""

    while time.time() < deadline:
        if proc.poll() is not None:
            last_err = f"Process exited prematurely with code {proc.returncode}"
            break
        try:
            hz_status, _ = _http_request("GET", f"{base_url}/healthz", timeout=2.0)
            st_status, st_body = _http_request(
                "GET",
                f"{base_url}/api/status",
                token=token or None,
                timeout=2.0,
            )
            if hz_status == 200 and st_status == 200 and isinstance(st_body, dict):
                ready = True
                break
            last_err = f"healthz={hz_status}, status={st_status}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.4)

    if not ready:
        _kill_pid_tree(proc.pid)
        tail = _tail_file(log_path)
        shutil.rmtree(home_dir, ignore_errors=True)
        print(
            json.dumps(
                {
                    "ok": False,
                    "run_id": run_id,
                    "error": f"Server failed to become ready: {last_err}",
                    "log_tail": tail,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1

    state = {
        "run_id": run_id,
        "pid": proc.pid,
        "base_url": base_url,
        "port": port,
        "home_dir": str(home_dir),
        "log_path": str(log_path),
        "token": token,
        "python": python_exe,
        "started_at": _utc_now(),
    }
    _save_state(state)
    printable = {k: v for k, v in state.items() if k != "token"}
    printable["token_configured"] = bool(token)
    print(json.dumps({"ok": True, **printable}, indent=2, ensure_ascii=False), flush=True)
    if args.serve:
        return int(proc.wait())
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    pid = int(state["pid"])
    base_url = state["base_url"]
    home_dir = Path(state["home_dir"])
    token = state.get("token") or None

    alive = _pid_alive(pid)
    home_exists = home_dir.is_dir()
    hz_ok = False
    st_ok = False
    status_payload: Any = None
    error: str | None = None

    if alive:
        try:
            hz_code, _ = _http_request("GET", f"{base_url}/healthz", timeout=3.0)
            hz_ok = hz_code == 200
            st_code, st_body = _http_request(
                "GET", f"{base_url}/api/status", token=token, timeout=3.0
            )
            st_ok = st_code == 200 and isinstance(st_body, dict)
            status_payload = st_body
        except Exception as exc:
            error = str(exc)
    else:
        error = f"Tracked PID {pid} is not running"

    healthy = bool(alive and home_exists and hz_ok and st_ok)
    report = {
        "ok": healthy,
        "run_id": state["run_id"],
        "pid": pid,
        "pid_alive": alive,
        "base_url": base_url,
        "home_dir": str(home_dir),
        "home_exists": home_exists,
        "healthz_ok": hz_ok,
        "status_ok": st_ok,
        "api_status": status_payload,
        "error": error,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if healthy else 1


def _parse_json_arg(raw: str | None) -> Any:
    if raw is None:
        return None
    if raw.startswith("@"):
        p = Path(raw[1:])
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(raw)


def cmd_api(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    base_url = state["base_url"].rstrip("/")
    path = args.path if args.path.startswith("/") else f"/{args.path}"
    url = f"{base_url}{path}"

    token: str | None = None
    if not args.no_auth:
        token = args.token if args.token is not None else (state.get("token") or None)

    body_obj = _parse_json_arg(args.json)
    status, body = _http_request(args.method, url, body_obj=body_obj, token=token, timeout=15.0)

    out_payload = {"status": status, "body": body}
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = REPO_ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": _utc_now(),
            "run_id": state["run_id"],
            "method": args.method.upper(),
            "path": path,
            "status": status,
            "body": body,
        }
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(out_payload, indent=2, ensure_ascii=False))
    return 0


def cmd_cli(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    cli_args = list(args.cli_args)
    if cli_args and cli_args[0] == "--":
        cli_args = cli_args[1:]
    if not cli_args:
        raise SystemExit("Pass CLI arguments after `cli -- <args...>`.")

    python_exe = state.get("python") or _resolve_python()
    cmd = [python_exe, "-m", "herandhim", *cli_args]
    env = os.environ.copy()
    env["HERANDHIM_HOME"] = state["home_dir"]
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    record = {
        "timestamp": _utc_now(),
        "run_id": state["run_id"],
        "command": cmd,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = REPO_ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(record, indent=2, ensure_ascii=False))
    return proc.returncode


def cmd_cleanup(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    run_id = state["run_id"]
    pid = int(state["pid"])
    home_dir = Path(state["home_dir"])

    _kill_pid_tree(pid)
    still_alive = _pid_alive(pid)

    if home_dir.exists():
        shutil.rmtree(home_dir, ignore_errors=True)

    sp = _state_path(run_id)
    if sp.is_file():
        sp.unlink()

    lp = _latest_path()
    if lp.is_file():
        try:
            latest = json.loads(lp.read_text(encoding="utf-8"))
            if latest.get("run_id") == run_id:
                lp.unlink()
        except Exception:
            pass

    if STATE_DIR.is_dir() and not any(STATE_DIR.iterdir()):
        STATE_DIR.rmdir()

    print(
        json.dumps(
            {
                "ok": not still_alive,
                "run_id": run_id,
                "pid_killed": pid,
                "pid_still_alive": still_alive,
                "home_removed": not home_dir.exists(),
                "evidence_preserved": True,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if not still_alive else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Komorebi AI verification harness")
    sub = parser.add_subparsers(dest="command", required=True)

    p_launch = sub.add_parser("launch", help="Start an isolated Komorebi AI instance")
    p_launch.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default: ephemeral)")
    p_launch.add_argument("--token", default="", help="Optional web access token")
    p_launch.add_argument("--run-id", default="", help="Run identifier (default: timestamp)")
    p_launch.add_argument(
        "--serve",
        action="store_true",
        help="Block after printing ready JSON until the server exits (use for daemon/background runners)",
    )
    p_launch.set_defaults(func=cmd_launch)

    p_doctor = sub.add_parser("doctor", help="Check whether tracked instance is healthy")
    p_doctor.add_argument("--run-id", default="", help="Run identifier (default: latest)")
    p_doctor.set_defaults(func=cmd_doctor)

    p_api = sub.add_parser("api", help="Call HTTP API on tracked instance")
    p_api.add_argument("method", help="HTTP method (GET, POST, DELETE, ...)")
    p_api.add_argument("path", help="Route path (e.g. /api/status)")
    p_api.add_argument("--json", default=None, help="JSON body string or @path/to/file.json")
    p_api.add_argument("--token", default=None, help="Override Bearer token")
    p_api.add_argument("--no-auth", action="store_true", help="Omit Authorization header")
    p_api.add_argument("--out", default="", help="Write proof JSON to file")
    p_api.add_argument("--run-id", default="", help="Run identifier (default: latest)")
    p_api.set_defaults(func=cmd_api)

    p_cli = sub.add_parser("cli", help="Run herandhim CLI against isolated HERANDHIM_HOME")
    p_cli.add_argument("--run-id", default="", help="Run identifier (default: latest)")
    p_cli.add_argument("--out", default="", help="Write proof JSON to file")
    p_cli.add_argument("cli_args", nargs=argparse.REMAINDER, help="Arguments passed to python -m herandhim")
    p_cli.set_defaults(func=cmd_cli)

    p_cleanup = sub.add_parser("cleanup", help="Stop spawned PID and clean disposable state")
    p_cleanup.add_argument("--run-id", default="", help="Run identifier (default: latest)")
    p_cleanup.set_defaults(func=cmd_cleanup)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
