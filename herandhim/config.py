"""
Centralised configuration for HerAndHim.

All runtime data lives under ``~/.herandhim/`` (the *home* directory):

    ~/.herandhim/
      herandhim.json          ← config file
      context/                 ← sessions, logs, memory, skills, …
      daemon.log               ← daemon output
      herandhim.pid           ← daemon PID

Load order (later sources override earlier ones):
  1. ~/.herandhim/herandhim.json
  2. Environment variables (highest priority)
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

# Where everything lives: config, memory, photos, the SQLite store.
_INITIAL_ENV_HOME = os.environ.get("HERANDHIM_HOME")
_INITIAL_HERANDHIM_BASE = (
    Path(_INITIAL_ENV_HOME) if _INITIAL_ENV_HOME else Path.home() / ".herandhim"
)
_HERANDHIM_BASE = _INITIAL_HERANDHIM_BASE

_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

# Parsed-config cache.
_configs: dict[str, dict] = {}
_config_paths: dict[str, Path | None] = {}


# One install, one config — but the cache stays keyed so tests can swap
# HERANDHIM_HOME without leaking a previous parse into the next one.
_CACHE_KEY = ""


def _tenant_key() -> str:
    return _CACHE_KEY or os.path.realpath(str(home()))


def home() -> Path:
    """The HerAndHim home directory (``~/.herandhim`` unless overridden)."""
    if _HERANDHIM_BASE != _INITIAL_HERANDHIM_BASE:
        return _HERANDHIM_BASE
    env_home = os.environ.get("HERANDHIM_HOME")
    if env_home != _INITIAL_ENV_HOME:
        return Path(env_home) if env_home else Path.home() / ".herandhim"
    return _HERANDHIM_BASE


def __getattr__(name: str):
    """Module-level dynamic attribute lookup (PEP 562).

    Exposes ``config.HERANDHIM_HOME`` as a *property* that resolves per-tenant
    on every access. Existing code reading ``config.HERANDHIM_HOME`` is auto-
    matically per-user without modification.
    """
    if name == "HERANDHIM_HOME":
        return home()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _strip_json5(text: str) -> str:
    """Strip // comments and trailing commas so standard json.loads works.

    Handles // inside quoted strings correctly (they are preserved).
    """
    result: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            # Consume the entire string literal (including escaped chars)
            j = i + 1
            while j < n:
                if text[j] == '\\':
                    j += 2
                elif text[j] == '"':
                    j += 1
                    break
                else:
                    j += 1
            result.append(text[i:j])
            i = j
        elif ch == '/' and i + 1 < n and text[i + 1] == '/':
            # Line comment — skip until end of line
            while i < n and text[i] != '\n':
                i += 1
        else:
            result.append(ch)
            i += 1
    text = "".join(result)
    text = _TRAILING_COMMA_RE.sub(r"\1", text)
    return text


def _find_config_file() -> Path | None:
    candidates = [
        home() / "herandhim.json",
        Path.cwd() / "herandhim.json",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _deep_get(data: dict, *keys: str, default: Any = None) -> Any:
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


def load(path: str | Path | None = None, *, force: bool = False) -> dict:
    """Load and cache configuration for the current tenant.

    Parsed once and cached; pass ``force=True`` after writing the file.
    """
    key = _tenant_key()

    if key in _configs and not force:
        return _configs[key]

    config_path = Path(path) if path else _find_config_file()
    _config_paths[key] = config_path
    raw: dict = {}

    if config_path and config_path.is_file():
        text = config_path.read_text(encoding="utf-8")
        text = _strip_json5(text)
        raw = json.loads(text)

    _configs[key] = raw
    return raw


def get(*keys: str, env: str | None = None, default: Any = None) -> Any:
    """Get a config value for the current tenant. Env var takes priority over JSON.

    Examples
    --------
    config.get("llm", "provider", env="LLM_PROVIDER", default="deepseek")
    config.get("channels", "telegram", "token", env="TELEGRAM_BOT_TOKEN")
    """
    key = _tenant_key()
    if key not in _configs:
        load()

    if env:
        env_val = os.environ.get(env)
        if env_val is not None:
            return env_val

    val = _deep_get(_configs.get(key, {}), *keys, default=default)
    return val


def get_int(*keys: str, env: str | None = None, default: int = 0) -> int:
    """Get an integer config value."""
    val = get(*keys, env=env, default=default)
    return int(val) if val is not None else default


def get_str(*keys: str, env: str | None = None, default: str = "") -> str:
    """Get a string config value."""
    val = get(*keys, env=env, default=default)
    return str(val) if val is not None else default


def get_list(*keys: str, env: str | None = None, default: list | None = None) -> list:
    """Get a list value.  Env var is parsed as comma-separated."""
    key = _tenant_key()
    if key not in _configs:
        load()

    if env:
        env_val = os.environ.get(env)
        if env_val is not None and env_val.strip():
            return [v.strip() for v in env_val.split(",") if v.strip()]

    val = _deep_get(_configs.get(key, {}), *keys)
    if isinstance(val, list):
        return val
    return default or []


def get_int_list(*keys: str, env: str | None = None) -> list[int]:
    """Get a list of integers.  Env var is parsed as comma-separated ints."""
    raw = get_list(*keys, env=env)
    return [int(v) for v in raw] if raw else []


def config_path() -> Path | None:
    """Return the path to the loaded config file for the current tenant."""
    return _config_paths.get(_tenant_key())


def as_dict() -> dict:
    """Return a copy of the full loaded config dict for the current tenant."""
    key = _tenant_key()
    if key not in _configs:
        load()
    return dict(_configs.get(key, {}))


def get_bool(*keys: str, env: str | None = None, default: bool = False) -> bool:
    """Get a boolean config value."""
    val = get(*keys, env=env, default=default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.lower() in ("1", "true", "yes")
    return bool(val) if val is not None else default


def per_group_isolation() -> bool:
    """Return True if per-group context isolation is enabled."""
    return get_bool("isolation", "perGroup", default=False)


# ── LINE Messaging API channel ────────────────────────────────────────────────


def line_channel_secret() -> str:
    """LINE channel secret (``channels.line.channelSecret`` / ``LINE_CHANNEL_SECRET``)."""
    return get_str("channels", "line", "channelSecret", env="LINE_CHANNEL_SECRET", default="").strip()


def line_channel_access_token() -> str:
    """LINE channel access token (``channels.line.channelAccessToken`` / ``LINE_CHANNEL_ACCESS_TOKEN``)."""
    return get_str(
        "channels", "line", "channelAccessToken", env="LINE_CHANNEL_ACCESS_TOKEN", default="",
    ).strip()


def line_allowed_users() -> list[str]:
    """Allowlisted LINE user IDs (``channels.line.allowedUsers`` / ``LINE_ALLOWED_USERS``)."""
    raw = get_list("channels", "line", "allowedUsers", env="LINE_ALLOWED_USERS")
    return [str(u).strip() for u in raw if str(u).strip()]


def line_public_base_url() -> str:
    """Public HTTPS base URL for LINE media replies (``channels.line.publicBaseUrl`` / ``LINE_PUBLIC_BASE_URL``)."""
    return get_str(
        "channels", "line", "publicBaseUrl", env="LINE_PUBLIC_BASE_URL", default="",
    ).strip().rstrip("/")


def line_monthly_push_cap() -> int:
    """Monthly LINE Push API cap (default 180; <= 0 disables cap)."""
    return get_int(
        "channels", "line", "monthlyPushCap", env="LINE_MONTHLY_PUSH_CAP", default=180,
    )


def line_text_debounce_sec() -> float:
    """Inbound multi-bubble text debounce window on LINE (seconds, default 1.8)."""
    raw = get("channels", "line", "textDebounceSec", env="LINE_TEXT_DEBOUNCE_SEC", default=1.8)
    try:
        return max(0.0, float(1.8 if raw is None else raw))
    except (TypeError, ValueError):
        return 1.8


def line_burst_mode() -> str:
    """Outbound LINE bubble pacing mode: 'economy' (default) or 'realistic'."""
    val = get_str("channels", "line", "burstMode", env="LINE_BURST_MODE", default="economy").strip().lower()
    return val if val in ("economy", "realistic") else "economy"


def web_text_debounce_sec() -> float:
    """Inbound multi-bubble text debounce window on WebSocket chat (seconds, default 1.5)."""
    raw = get("web", "textDebounceSec", env="HERANDHIM_WEB_TEXT_DEBOUNCE_SEC", default=1.5)
    try:
        return max(0.0, float(1.5 if raw is None else raw))
    except (TypeError, ValueError):
        return 1.5


def web_burst_pacing() -> bool:
    """Whether WebSocket chat emits staggered bubble frames for multi-bubble replies."""
    return get_bool("web", "burstPacing", default=True)


def relationship_start_mode() -> str:
    """Initial relationship stage on first setup: 'just_met' (default) or 'dating'."""
    val = get_str(
        "relationship", "startMode", env="HERANDHIM_RELATIONSHIP_START_MODE", default="just_met",
    ).strip().lower()
    return val if val in ("just_met", "dating") else "just_met"


def relationship_pacing() -> str:
    """Relationship progression pacing preset: 'fast', 'balanced' (default), or 'slow_burn'."""
    val = get_str(
        "relationship", "pacing", env="HERANDHIM_RELATIONSHIP_PACING", default="balanced",
    ).strip().lower()
    return val if val in ("fast", "balanced", "slow_burn") else "balanced"


def conflict_sensitivity() -> str:
    """Conflict / pouting sensitivity preset: 'gentle', 'realistic' (default), or 'sensitive'."""
    val = get_str(
        "relationship", "conflictSensitivity", env="HERANDHIM_CONFLICT_SENSITIVITY", default="realistic",
    ).strip().lower()
    return val if val in ("gentle", "realistic", "sensitive") else "realistic"


def busy_mode_enabled() -> bool:
    """Whether structured Busy/Sleeping Mode reply pacing & delayed callbacks are enabled."""
    return get_bool("life", "busyMode", env="HERANDHIM_BUSY_MODE", default=True)


def sync_clock_with_user() -> bool:
    """Whether the companion's daily clock syncs to the user's timezone (default True)."""
    return get_bool("companion", "syncClockWithUser", env="HERANDHIM_SYNC_CLOCK_WITH_USER", default=True)


def human_imperfection_enabled() -> bool:
    """Whether occasional human typo+correction bubbles are enabled."""
    return get_bool("life", "humanImperfection", env="HERANDHIM_HUMAN_IMPERFECTION", default=True)


def line_send_stickers() -> bool:
    """Whether the companion occasionally attaches LINE stickers on replies."""
    return get_bool("channels", "line", "sendStickers", env="LINE_SEND_STICKERS", default=True)


def proactive_d_reflection() -> bool:
    """Whether the D-Reflection editorial gate filters proactive candidates via LLM."""
    return get_bool("proactive", "dReflection", env="HERANDHIM_PROACTIVE_D_REFLECTION", default=True)


PROACTIVE_PRIMARY_CHANNELS = ("all", "telegram", "line")


def proactive_primary_channel() -> str:
    """Primary channel for proactive messages & scheduled selfies: 'all' (default), 'telegram', or 'line'."""
    val = get_str(
        "proactive", "primaryChannel", env="HERANDHIM_PROACTIVE_PRIMARY_CHANNEL", default="all",
    ).strip().lower()
    return val if val in PROACTIVE_PRIMARY_CHANNELS else "all"


def proactive_channel_allowed(channel: str) -> bool:
    """Return True if *channel* ('telegram' or 'line') is enabled by proactive.primaryChannel."""
    primary = proactive_primary_channel()
    if primary == "all":
        return True
    return str(channel or "").strip().lower() == primary


def voice_surprise_enabled() -> bool:
    """Whether emotional voice note surprises are enabled on special moments."""
    return get_bool("tts", "voiceSurprise", env="HERANDHIM_VOICE_SURPRISE", default=True)


def voice_surprise_cooldown_hours() -> float:
    """Minimum hours between unprompted voice surprises per session (default 24h)."""
    raw = get("tts", "voiceSurpriseCooldownHours", env="HERANDHIM_VOICE_SURPRISE_COOLDOWN_HOURS", default=24.0)
    try:
        return max(1.0, float(24.0 if raw is None else raw))
    except (TypeError, ValueError):
        return 24.0


def voice_surprise_max_chars() -> int:
    """Maximum text length eligible for an emotional voice note surprise (default 220)."""
    return max(40, get_int("tts", "voiceSurpriseMaxChars", env="HERANDHIM_VOICE_SURPRISE_MAX_CHARS", default=220))


# ── Web dashboard exposure ───────────────────────────────────────────────────
#
# The dashboard drives the agent, which can run shell commands and read the
# install's memory and keys. It therefore binds to loopback unless told
# otherwise, and any non-loopback bind must be gated by an access token.

DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 7788

_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]", "0:0:0:0:0:0:0:1"}


def is_loopback_host(host: str) -> bool:
    """True if binding *host* only accepts connections from this machine."""
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    if h in _LOOPBACK_NAMES:
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def web_host() -> str:
    """The interface the dashboard binds (``web.host`` / ``HERANDHIM_WEB_HOST``)."""
    return get_str("web", "host", env="HERANDHIM_WEB_HOST", default=DEFAULT_WEB_HOST).strip() or DEFAULT_WEB_HOST


def web_port() -> int:
    return get_int("web", "port", env="HERANDHIM_WEB_PORT", default=DEFAULT_WEB_PORT)


def web_is_loopback() -> bool:
    """True when the dashboard is reachable only from this machine."""
    return is_loopback_host(web_host())


def web_access_token() -> str:
    """Shared secret gating the dashboard (``web.accessToken`` /
    ``HERANDHIM_WEB_ACCESS_TOKEN``). Empty means no token is configured."""
    return get_str("web", "accessToken", env="HERANDHIM_WEB_ACCESS_TOKEN", default="").strip()


def run_command_enabled() -> bool:
    """Whether the agent may use the ``run_command`` shell tool.

    ``tools.runCommand`` / ``HERANDHIM_TOOLS_RUN_COMMAND``:
      true / false   explicit
      "auto"         (default) on only while the dashboard binds loopback.
                     A network-exposed install — Docker, Fly, ``0.0.0.0`` —
                     has to opt in; the token gate is the only thing between
                     the internet and a shell otherwise.
    """
    raw = get("tools", "runCommand", env="HERANDHIM_TOOLS_RUN_COMMAND", default="auto")
    if isinstance(raw, bool):
        return raw
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on", "always"):
        return True
    if val in ("0", "false", "no", "off", "never"):
        return False
    return web_is_loopback()


def group_context_dir(session_id: str) -> Path:
    """Return the per-group context directory for *session_id* (per-tenant).

    Maps ``session_id`` (e.g. ``telegram:123``) to a safe filesystem path
    under ``<tenant home>/context/groups/<safe_id>/``.
    """
    safe = re.sub(r"[^\w\-]", "_", session_id)
    return home() / "context" / "groups" / safe


def files_dir() -> Path:
    """Return the shared files directory for the current tenant."""
    d = home() / "context" / "files"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clear_files() -> int:
    """Delete all files in the shared files directory. Returns count removed."""
    d = files_dir()
    count = 0
    for entry in d.iterdir():
        try:
            if entry.is_file():
                entry.unlink()
                count += 1
            elif entry.is_dir():
                import shutil
                shutil.rmtree(entry)
                count += 1
        except OSError:
            pass
    return count


def reset() -> None:
    """Clear the cached config (mainly for testing)."""
    global _config, _config_path
    _config = None
    _config_path = None
    _configs.clear()
    _config_paths.clear()
