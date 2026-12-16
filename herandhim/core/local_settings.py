"""
Local single-user settings — the Telegram bot token, its chat id, and
integration API keys, persisted in ``herandhim.json``.

The hosted product kept these per-user in Postgres; the self-hosted build has
exactly one user, so they live in the local config file alongside everything
else. Thin read/write helpers used by the web dashboard's Telegram-connect
panel and the Arsenal (integrations) tab.
"""

from __future__ import annotations

import json
import re

from .. import config

# Telegram bot tokens look like ``123456789:AA<35 chars>``.
BOT_TOKEN_RE = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{30,}$")


def _write(mutate) -> None:
    """Load the config dict, apply ``mutate(dict)`` in place, persist, reload."""
    data = config.as_dict() or {}
    mutate(data)
    path = config.config_path() or (config.HERANDHIM_HOME / "herandhim.json")
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    config.load(str(path), force=True)


# ── Telegram ──────────────────────────────────────────────────────────────

def get_telegram() -> dict:
    """Presence flag + chat id — never echoes the token itself."""
    return {
        "hasToken": bool(config.get_str("channels", "telegram", "token", default="")),
        "chatId": config.get("channels", "telegram", "chatId", default=None),
    }


_UNSET = object()


def set_telegram(token=_UNSET, chat_id=_UNSET) -> None:
    """Update the Telegram token and/or chat id in local config.

    Each field is only touched when passed: ``token=""`` clears the token,
    a non-empty ``token`` sets it, and omitting ``token`` leaves it as-is
    (so learning the chat id never wipes the token, and vice versa).
    """
    def _mut(d: dict) -> None:
        tg = d.setdefault("channels", {}).setdefault("telegram", {})
        if token is not _UNSET:
            if token:
                tg["token"] = token
            else:
                tg.pop("token", None)
        if chat_id is not _UNSET and chat_id is not None:
            tg["chatId"] = chat_id
    _write(_mut)


# ── LINE Messaging API ────────────────────────────────────────────────────


def get_line() -> dict:
    """Return LINE configuration status without echoing secret or access token."""
    has_secret = bool(config.line_channel_secret())
    has_token = bool(config.line_channel_access_token())
    return {
        "hasSecret": has_secret,
        "hasAccessToken": has_token,
        "configured": has_secret and has_token,
        "allowedUsers": config.line_allowed_users(),
        "userId": config.get_str("channels", "line", "userId", default="").strip(),
        "publicBaseUrl": config.line_public_base_url(),
        "monthlyPushCap": config.line_monthly_push_cap(),
    }


def set_line(
    channel_secret=_UNSET,
    channel_access_token=_UNSET,
    allowed_users=_UNSET,
    user_id=_UNSET,
    public_base_url=_UNSET,
    monthly_push_cap=_UNSET,
) -> None:
    """Update LINE settings in local config; omitted fields remain unchanged."""

    def _mut(d: dict) -> None:
        line = d.setdefault("channels", {}).setdefault("line", {})
        if channel_secret is not _UNSET:
            if channel_secret:
                line["channelSecret"] = channel_secret
            else:
                line.pop("channelSecret", None)
        if channel_access_token is not _UNSET:
            if channel_access_token:
                line["channelAccessToken"] = channel_access_token
            else:
                line.pop("channelAccessToken", None)
        if allowed_users is not _UNSET:
            line["allowedUsers"] = [str(u).strip() for u in (allowed_users or []) if str(u).strip()]
        if user_id is not _UNSET:
            if user_id:
                line["userId"] = str(user_id).strip()
            else:
                line.pop("userId", None)
        if public_base_url is not _UNSET:
            cleaned_url = str(public_base_url or "").strip().rstrip("/")
            if cleaned_url:
                line["publicBaseUrl"] = cleaned_url
            else:
                line.pop("publicBaseUrl", None)
        if monthly_push_cap is not _UNSET and monthly_push_cap is not None:
            line["monthlyPushCap"] = int(monthly_push_cap)

    _write(_mut)


# ── Integrations (Arsenal API-key tools) ────────────────────────────────────

_INTEGRATION_CONFIG_PATHS: dict[str, tuple[str, ...]] = {
    "tavily": ("tavily", "apiKey"),
    "deepgram": ("deepgram", "apiKey"),
    "elevenlabs": ("elevenlabs", "apiKey"),
    "openai_images": ("skills", "openai", "apiKey"),
}


def get_integrations() -> dict:
    raw = config.get("integrations", default={}) or {}
    out = dict(raw)
    for name, path in _INTEGRATION_CONFIG_PATHS.items():
        entry = out.get(name)
        if isinstance(entry, dict) and entry.get("api_key"):
            continue
        val = config.get_str(*path, default="").strip()
        if val:
            merged = dict(entry) if isinstance(entry, dict) else {}
            merged["api_key"] = val
            out[name] = merged
    return out


def set_integration(name: str, value: dict | None) -> None:
    def _mut(d: dict) -> None:
        integ = d.setdefault("integrations", {})
        if value is None:
            integ.pop(name, None)
        else:
            integ[name] = value

        cfg_path = _INTEGRATION_CONFIG_PATHS.get(name)
        if cfg_path:
            if value and value.get("api_key"):
                cur = d
                for k in cfg_path[:-1]:
                    if not isinstance(cur.get(k), dict):
                        cur[k] = {}
                    cur = cur[k]
                cur[cfg_path[-1]] = value["api_key"]
            elif value is None:
                cur = d
                for k in cfg_path[:-1]:
                    cur = cur.get(k) if isinstance(cur, dict) else None
                    if cur is None:
                        break
                if isinstance(cur, dict) and cfg_path[-1] in cur:
                    cur[cfg_path[-1]] = ""
    _write(_mut)
