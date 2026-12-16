"""
Windows Task Scheduler background service helper (3.8).

Registers a per-user logon task using Task Scheduler XML Schema 1.3
(``LeastPrivilege`` — no Administrator privileges required) that launches
``herandhim start --foreground`` at logon and restarts automatically on crash.
"""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from . import config

DEFAULT_TASK_NAME = "HerAndHim"


def _default_user_id() -> str:
    domain = os.environ.get("USERDOMAIN", "").strip()
    user = os.environ.get("USERNAME", "").strip() or getpass.getuser()
    if domain and user and "\\" not in user:
        return f"{domain}\\{user}"
    return user


def _resolve_python_exe(python_exe: str | None = None) -> str:
    exe = python_exe or sys.executable
    p = Path(exe)
    if os.name == "nt" and p.name.lower() == "python.exe":
        pythonw = p.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(p)


def build_task_xml(
    task_name: str = DEFAULT_TASK_NAME,
    python_exe: str | None = None,
    working_dir: str | None = None,
    *,
    config_path: str | None = None,
    user_id: str | None = None,
) -> str:
    """Build a Windows Task Scheduler XML (Schema 1.3) definition."""
    exe = _resolve_python_exe(python_exe)
    cwd = str(working_dir or config.HERANDHIM_HOME)
    uid = user_id or _default_user_id()

    args = "-m herandhim start --foreground"
    if config_path:
        args = f'-m herandhim --config "{config_path}" start --foreground'

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>HerAndHim AI Companion background service ({escape(task_name)})</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(uid)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(uid)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <DisallowStartOnRemoteAppSession>false</DisallowStartOnRemoteAppSession>
    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(exe)}</Command>
      <Arguments>{escape(args)}</Arguments>
      <WorkingDirectory>{escape(cwd)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def install_service(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    config_path: str | None = None,
    python_exe: str | None = None,
    working_dir: str | None = None,
) -> tuple[bool, str]:
    """Install (or replace) the Windows Task Scheduler logon service."""
    if os.name != "nt":
        return False, "Windows Task Scheduler service is only supported on Windows."

    cwd = str(working_dir or config.HERANDHIM_HOME)
    os.makedirs(cwd, exist_ok=True)
    xml_text = build_task_xml(
        task_name=task_name,
        python_exe=python_exe,
        working_dir=cwd,
        config_path=config_path,
    )

    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="herandhim_task_", suffix=".xml")
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml_text)

        proc = subprocess.run(
            ["schtasks", "/Create", "/TN", task_name, "/XML", tmp_path, "/F"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
        if proc.returncode == 0:
            return True, (proc.stdout or "").strip() or f"Installed Windows task '{task_name}'."
        err = (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
        return False, f"schtasks /Create failed: {err}"
    except Exception as exc:
        return False, f"Failed to install Windows task: {exc}"
    finally:
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def uninstall_service(task_name: str = DEFAULT_TASK_NAME) -> tuple[bool, str]:
    """Remove the Windows Task Scheduler task."""
    if os.name != "nt":
        return False, "Windows Task Scheduler service is only supported on Windows."
    try:
        proc = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
        if proc.returncode == 0:
            return True, (proc.stdout or "").strip() or f"Removed Windows task '{task_name}'."
        err = (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
        return False, f"schtasks /Delete failed: {err}"
    except Exception as exc:
        return False, f"Failed to uninstall Windows task: {exc}"


def service_status(task_name: str = DEFAULT_TASK_NAME) -> dict[str, Any]:
    """Query Windows Task Scheduler status for *task_name*."""
    if os.name != "nt":
        return {"supported": False, "installed": False, "task_name": task_name, "status": "unsupported"}
    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return {
                "supported": True,
                "installed": False,
                "task_name": task_name,
                "status": "not_installed",
                "detail": (proc.stderr or proc.stdout or "").strip(),
            }
        fields: dict[str, str] = {}
        for line in (proc.stdout or "").splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                key = k.strip()
                if key and key not in fields:
                    fields[key] = v.strip()
        return {
            "supported": True,
            "installed": True,
            "task_name": task_name,
            "status": fields.get("Status", "Installed"),
            "last_result": fields.get("Last Result", ""),
            "next_run": fields.get("Next Run Time", ""),
        }
    except Exception as exc:
        return {"supported": True, "installed": False, "task_name": task_name, "status": "error", "detail": str(exc)}


__all__ = [
    "DEFAULT_TASK_NAME",
    "build_task_xml",
    "install_service",
    "service_status",
    "uninstall_service",
]
