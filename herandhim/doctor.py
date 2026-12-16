"""
Doctor preflight checks (3.8) — inspect system, config, channels, and data health.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from . import config
from .core.jsonl_utils import inspect_jsonl_health


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def run_doctor(config_path: str | None = None) -> dict[str, Any]:
    """Run all preflight diagnostics and return a structured report."""
    if config_path:
        config.load(config_path, force=True)
    else:
        config.load()

    checks: list[dict[str, str]] = []

    # 1. Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):
        checks.append(_check("python", "pass", f"Python {py_ver}"))
    else:
        checks.append(_check("python", "fail", f"Python {py_ver} (< 3.10 unsupported)"))

    # 2. Config file
    cfg_path = config.config_path() or (config.HERANDHIM_HOME / "herandhim.json")
    if Path(cfg_path).is_file():
        try:
            json.loads(Path(cfg_path).read_text(encoding="utf-8"))
            checks.append(_check("config", "pass", f"Valid JSON at {cfg_path}"))
        except Exception as exc:
            checks.append(_check("config", "fail", f"Invalid JSON in {cfg_path}: {exc}"))
    else:
        checks.append(_check("config", "warn", f"Config file not found yet ({cfg_path})"))

    # 3. Primary LLM provider & API key
    from .main import _OPENAI_COMPATIBLE, _PROVIDER_ALIASES

    raw_provider = config.get_str("llm", "provider", env="LLM_PROVIDER", default="deepseek").lower()
    provider = _PROVIDER_ALIASES.get(raw_provider, raw_provider)
    spec = _OPENAI_COMPATIBLE.get(provider)

    if provider in ("ollama", "local", "lmstudio", "custom") or (spec and not spec.get("needs_key", True)):
        checks.append(_check("llm_primary", "pass", f"Provider '{raw_provider}' (local/custom endpoint)"))
    elif provider in ("claude", "anthropic"):
        api_key = config.get_str("llm", "claude", "apiKey", env="ANTHROPIC_API_KEY", default="")
        if api_key:
            checks.append(_check("llm_primary", "pass", f"Provider '{raw_provider}' API key configured"))
        else:
            checks.append(_check("llm_primary", "fail", f"Missing API key for '{raw_provider}' (ANTHROPIC_API_KEY)"))
    elif provider == "gemini":
        api_key = config.get_str("llm", "gemini", "apiKey", env="GEMINI_API_KEY", default="")
        if api_key:
            checks.append(_check("llm_primary", "pass", "Provider 'gemini' API key configured"))
        else:
            checks.append(_check("llm_primary", "fail", "Missing API key for 'gemini' (GEMINI_API_KEY)"))
    elif spec is not None:
        env_key = spec["env"]
        api_key = config.get_str("llm", provider, "apiKey", env=env_key, default="")
        if api_key:
            checks.append(_check("llm_primary", "pass", f"Provider '{raw_provider}' API key configured"))
        else:
            checks.append(_check("llm_primary", "fail", f"Missing API key for '{raw_provider}' ({env_key})"))
    else:
        env_key = f"{provider.upper()}_API_KEY"
        api_key = config.get_str("llm", provider, "apiKey", env=env_key, default="")
        if api_key:
            checks.append(_check("llm_primary", "pass", f"Provider '{raw_provider}' API key configured"))
        else:
            checks.append(_check("llm_primary", "fail", f"Missing API key for '{raw_provider}' ({env_key})"))

    # 4. Vision provider (optional)
    vis_provider = config.get_str("llm", "vision", "provider", env="VISION_PROVIDER", default="")
    gemini_key = config.get_str("llm", "gemini", "apiKey", env="GEMINI_API_KEY", default="")
    if vis_provider:
        checks.append(_check("llm_vision", "pass", f"Dedicated vision provider '{vis_provider}' configured"))
    elif gemini_key:
        checks.append(_check("llm_vision", "pass", "Gemini vision fallback configured (quota-guarded)"))
    else:
        checks.append(_check("llm_vision", "warn", "No vision fallback key set (photo input disabled for text-only primary)"))

    # 5. Context directory writable
    ctx_dir = Path(config.HERANDHIM_HOME) / "context"
    try:
        ctx_dir.mkdir(parents=True, exist_ok=True)
        probe = ctx_dir / ".doctor_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks.append(_check("context_dir", "pass", f"Writable: {ctx_dir}"))
    except Exception as exc:
        checks.append(_check("context_dir", "fail", f"Context directory not writable ({ctx_dir}): {exc}"))

    # 6. JSONL health
    jsonl_targets = [
        ctx_dir / "affect" / "emotional_graph.jsonl",
        ctx_dir / "memory" / "timeline.jsonl",
        ctx_dir / "compaction" / "history.jsonl",
    ]
    corrupt_summary: list[str] = []
    for jp in jsonl_targets:
        if jp.is_file():
            h = inspect_jsonl_health(jp)
            if h["corrupt_lines"] > 0:
                corrupt_summary.append(f"{jp.name}:{h['corrupt_lines']} corrupt")
    if corrupt_summary:
        checks.append(_check("jsonl_health", "warn", "Corrupt lines skipped safely: " + ", ".join(corrupt_summary)))
    else:
        checks.append(_check("jsonl_health", "pass", "All existing JSONL logs clean"))

    # 7. LINE channel
    line_secret = config.get_str("channels", "line", "channelSecret", env="LINE_CHANNEL_SECRET", default="")
    line_token = config.get_str("channels", "line", "channelAccessToken", env="LINE_CHANNEL_ACCESS_TOKEN", default="")
    line_pub = config.line_public_base_url() if hasattr(config, "line_public_base_url") else ""
    if line_secret and line_token:
        if line_pub and not line_pub.startswith("https://"):
            checks.append(_check("channel_line", "warn", "LINE credentials set, but publicBaseUrl is not HTTPS (selfie/voice disabled)"))
        else:
            checks.append(_check("channel_line", "pass", "LINE channel configured"))
    elif line_secret or line_token:
        checks.append(_check("channel_line", "warn", "Partial LINE config (need both channelSecret and channelAccessToken)"))
    else:
        checks.append(_check("channel_line", "warn", "LINE channel not configured"))

    # 8. Telegram channel
    tg_token = config.get_str("channels", "telegram", "token", env="TELEGRAM_BOT_TOKEN", default="")
    if tg_token:
        checks.append(_check("channel_telegram", "pass", "Telegram bot token configured"))
    else:
        checks.append(_check("channel_telegram", "warn", "Telegram channel not configured"))

    # 9. ffmpeg (optional, needed for LINE WAV->M4A voice replies)
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        checks.append(_check("ffmpeg", "pass", f"Found at {ffmpeg_path}"))
    else:
        checks.append(_check("ffmpeg", "warn", "ffmpeg not found in PATH (LINE WAV voice conversion unavailable)"))

    # 10. Daemon / Windows Task Scheduler service
    from .daemon import daemon_status
    d_stat = daemon_status()
    daemon_detail = f"daemon running (PID {d_stat['pid']})" if d_stat else "daemon not running"
    if os.name == "nt":
        from .windows_service import service_status
        w_stat = service_status()
        svc_detail = (
            f"Windows task '{w_stat['task_name']}' ({w_stat['status']})"
            if w_stat.get("installed")
            else "Windows logon task not installed"
        )
        checks.append(_check("service", "pass" if (d_stat or w_stat.get("installed")) else "warn", f"{daemon_detail}; {svc_detail}"))
    else:
        checks.append(_check("service", "pass" if d_stat else "warn", daemon_detail))

    has_fail = any(c["status"] == "fail" for c in checks)
    return {"ok": not has_fail, "checks": checks}


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format a doctor report dict for terminal display."""
    icons = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]"}
    lines = ["", "Komorebi / HerAndHim Doctor", "=" * 32]
    for c in report.get("checks", []):
        tag = icons.get(c.get("status", "warn"), "[INFO]")
        lines.append(f"  {tag} {c['name']:<18} {c['detail']}")
    lines.append("=" * 32)
    lines.append("Status: READY" if report.get("ok") else "Status: ACTION REQUIRED (fix [FAIL] items)")
    lines.append("")
    return "\n".join(lines)


__all__ = ["format_doctor_report", "run_doctor"]
