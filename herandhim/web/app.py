"""
FastAPI application for the HerAndHim Web Dashboard.

Provides REST endpoints for config/skills/status inspection, a config
save endpoint for editing settings from the browser, and a WebSocket
endpoint for real-time chat with the agent.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import config
from .. import init as claw_init
from ..core import timectx
from ..core.agent import Agent
from ..core.llm.base import LLMProvider
from ..core.persistent_agent import PersistentAgent
from ..core.session_store import SessionStore
from ..core.skill_loader import SkillRegistry

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Agent cache (one entry — kept as a dict so _reset_agent() is a pop).
_agents: dict[str, Agent] = {}
_provider: LLMProvider | None = None
_start_time: float = 0.0
_build_provider_fn = None
_active_bots: list = []
_chat_lock: asyncio.Lock | None = None
_fastapi_app: FastAPI | None = None

# Tracks which user homes have already been bootstrapped with templates this
# process lifetime — avoids re-running init() on every request.
_initialized_users: set[str] = set()

WEB_SESSION_ID = "web:dashboard"


def _get_chat_lock() -> asyncio.Lock:
    """Lazily create the web chat lock (must be done inside the event loop)."""
    global _chat_lock
    if _chat_lock is None:
        _chat_lock = asyncio.Lock()
    return _chat_lock



def _global_scheduler():
    """The daemon's APScheduler instance, when server.py started one."""
    try:
        from .. import server as _srv
        return _srv.get_global_scheduler()
    except Exception:
        return None


def create_app(
    provider: LLMProvider | None,
    *,
    build_provider_fn=None,
    host: str | None = None,
) -> FastAPI:
    """Build and return the FastAPI app.

    Parameters
    ----------
    provider          : LLM provider (may be None if not yet configured)
    build_provider_fn : callable that rebuilds the provider from config
                        (used after config save to hot-reload the provider)
    host              : the interface the server will bind. Decides the auth
                        policy — see :mod:`herandhim.web.access`. Raises
                        ``WebAuthError`` for a non-loopback bind without an
                        access token; defaults to ``config.web_host()``.
    """
    global _provider, _start_time, _build_provider_fn, _fastapi_app
    _provider = provider
    _start_time = time.time()
    _build_provider_fn = build_provider_fn

    from .access import AccessTokenMiddleware, WebAuth, healthz, make_access_routes

    auth = WebAuth.from_config(host if host is not None else config.web_host())

    app = FastAPI(title="her & him", docs_url=None, redoc_url=None)
    _fastapi_app = app
    app.state.auth = auth

    # Innermost middleware: everything under /api and /ws is gated when a
    # token is configured (always, for a non-loopback bind).
    app.add_middleware(AccessTokenMiddleware, auth=auth)

    # Only needed if you front the dashboard from a different origin.
    origins = [o.strip() for o in
               os.environ.get("HERANDHIM_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.add_api_route("/", _serve_index, methods=["GET"], response_class=HTMLResponse)
    access_status, access_unlock, access_lock = make_access_routes(auth)
    app.add_api_route("/healthz", healthz, methods=["GET"])
    app.add_api_route("/api/access/status", access_status, methods=["GET"])
    app.add_api_route("/api/access/unlock", access_unlock, methods=["POST"])
    app.add_api_route("/api/access/lock", access_lock, methods=["POST"])
    app.add_api_route("/api/user/telegram", _api_user_telegram_get, methods=["GET"])
    app.add_api_route("/api/user/telegram", _api_user_telegram_save, methods=["POST"])
    app.add_api_route("/api/user/line", _api_user_line_get, methods=["GET"])
    app.add_api_route("/api/user/line", _api_user_line_save, methods=["POST"])
    app.add_api_route("/webhook/line", _webhook_line, methods=["POST"])
    app.add_api_route("/media/line/{token}", _serve_line_media, methods=["GET"])
    app.add_api_route("/api/setup/options", _api_setup_options, methods=["GET"])
    app.add_api_route("/api/setup/companion", _api_setup_companion_get, methods=["GET"])
    app.add_api_route("/api/setup/companion", _api_setup_companion_save, methods=["POST"])
    app.add_api_route("/api/chat/history", _api_chat_history, methods=["GET"])
    app.add_api_route("/api/chat/greeting", _api_chat_greeting, methods=["GET"])
    app.add_api_route("/api/tools", _api_tools_list, methods=["GET"])
    app.add_api_route("/api/tools/{name}/connect", _api_tool_connect, methods=["POST"])
    app.add_api_route("/api/tools/{name}", _api_tool_disconnect, methods=["DELETE"])
    app.add_api_route("/api/config", _api_config_get, methods=["GET"])
    app.add_api_route("/api/config", _api_config_save, methods=["POST"])
    app.add_api_route("/api/skills", _api_skills, methods=["GET"])
    app.add_api_route("/api/status", _api_status, methods=["GET"])
    app.add_api_route("/api/memories", _api_memories, methods=["GET"])
    app.add_api_route("/api/identity", _api_identity, methods=["GET"])
    app.add_api_route("/api/identity/soul", _api_save_soul, methods=["POST"])
    app.add_api_route("/api/identity/persona", _api_save_persona, methods=["POST"])
    app.add_api_route("/api/identity/tools", _api_get_tools_notes, methods=["GET"])
    app.add_api_route("/api/identity/tools", _api_save_tools_notes, methods=["POST"])
    app.add_api_route("/api/memory/index", _api_get_index, methods=["GET"])
    app.add_api_route("/api/memory/index", _api_save_index, methods=["POST"])
    app.add_api_route("/api/transcribe", _api_transcribe, methods=["POST"])

    # Sanctum landing-page APIs
    from . import sanctum_api
    app.add_api_route("/api/sanctum/photos", sanctum_api.photos, methods=["GET"])
    app.add_api_route("/api/sanctum/photo/{filename}/pin", sanctum_api.pin_photo, methods=["POST"])
    app.add_api_route("/api/sanctum/photo/{filename}", sanctum_api.photo, methods=["GET"])
    app.add_api_route("/api/sanctum/status", sanctum_api.status, methods=["GET"])
    app.add_api_route("/api/sanctum/milestones", sanctum_api.milestones, methods=["GET"])
    # Legacy aliases
    app.add_api_route("/api/channels", _api_channels_status, methods=["GET"])
    app.add_api_route("/api/channels/restart", _api_channels_restart, methods=["POST"])
    app.add_api_route("/api/files/clear", _api_clear_files, methods=["POST"])
    app.add_api_route("/api/files", _api_list_files, methods=["GET"])
    app.add_api_websocket_route("/ws/chat", _ws_chat)

    return app


# One agent per install; the dict is kept so _reset_agent() stays cheap.
_CACHE_KEY = "_single"


def _tenant_cache_key() -> str:
    return _CACHE_KEY


def _session_id_for_current_user() -> str:
    return WEB_SESSION_ID


def _ensure_user_initialized() -> None:
    """On first request, lay down the default soul / persona / profile."""
    if _CACHE_KEY in _initialized_users:
        return
    try:
        claw_init()
    except Exception as exc:
        logger.warning("[Web] init() failed: %s", exc)
    _initialized_users.add(_CACHE_KEY)


def _get_agent() -> Agent | None:
    """Return (or lazily build) the agent for the current request's tenant."""
    key = _tenant_cache_key()
    if key in _agents:
        return _agents[key]
    if _provider is None:
        return None

    _ensure_user_initialized()

    try:
        verbose = config.get("agent", "verbose", default=False)
        try:
            from .. import server as _srv
            cron_mgr = getattr(_srv, "_cron_scheduler", None)
            shared_rag = getattr(_srv, "_shared_rag", None)
        except Exception:
            cron_mgr = None
            shared_rag = None
        # Use a tenant-wide session id so the dashboard and Telegram share one
        # conversation history per user. In single-tenant mode the key collapses
        # to "_single" and everything is unified anyway.
        agent = PersistentAgent(
            provider=_provider,
            verbose=bool(verbose),
            store=SessionStore(),       # SessionStore reads HERANDHIM_HOME → per-tenant
            session_id=_session_id_for_current_user(),
            cron_manager=cron_mgr,
            rag=shared_rag,
        )
    except Exception as exc:
        logger.warning("[Web] Agent init for tenant %s failed: %s", key, exc)
        return None
    _agents[key] = agent
    return agent


def _reset_agent() -> None:
    """Drop the current tenant's cached agent (forces rebuild on next call)."""
    _agents.pop(_tenant_cache_key(), None)


# ── HTML ──────────────────────────────────────────────────────────────────────

async def _serve_index():
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(index_path.read_text(encoding="utf-8"))



# ── User settings ─────────────────────────────────────────────────────────────

async def _api_user_telegram_get(request: Request):
    """Return whether a Telegram bot token is saved (never echoes the token)."""
    from ..core import local_settings
    return JSONResponse(local_settings.get_telegram())


async def _api_user_telegram_save(request: Request):
    """Save / clear the Telegram bot token in the local config, then hot-start
    (or stop) the bot in-process.

    Pass ``{"token": "..."}`` to set, ``{"token": ""}`` to clear. Optional
    ``"chatId"`` integer enables proactive messaging.
    """
    from ..core import local_settings

    body = await request.json() if await request.body() else {}
    token_raw = (body or {}).get("token", "")
    token = token_raw.strip() if isinstance(token_raw, str) else ""
    chat_id_raw = (body or {}).get("chatId")

    if token and not local_settings.BOT_TOKEN_RE.match(token):
        return JSONResponse(
            {"error": "Doesn't look like a bot token — format is 123456789:AA…"},
            status_code=400,
        )

    chat_id: int | None = None
    if chat_id_raw not in (None, ""):
        try:
            chat_id = int(chat_id_raw)
        except (TypeError, ValueError):
            return JSONResponse({"error": "chatId must be an integer"}, status_code=400)

    local_settings.set_telegram(token=token, chat_id=chat_id)

    note = "Token saved."
    hot_status = "no_change"
    try:
        if not token:
            stopped = await _stop_channels()
            hot_status = "stopped" if stopped else "no_change"
            if stopped:
                note = "Token cleared; bot stopped."
        elif _provider is None:
            hot_status = "deferred_no_provider"
            note = "Token saved. Add your LLM key, then the bot activates."
        else:
            started = await _maybe_start_channels()
            if "telegram" in started:
                hot_status = "started"
                note = "Bot active now — try messaging it."
            else:
                hot_status = "already_running"
                note = "Token saved."
    except Exception as exc:
        logger.exception("[telegram] post-save flow failed: %s", exc)
        hot_status = "exception"

    return JSONResponse({
        "ok": True, "hasToken": bool(token),
        "hotStatus": hot_status, "note": note,
    })


async def _api_user_line_get(request: Request):
    """Return LINE configuration status, push quota, and webhook path (never echoes secrets)."""
    from ..channels.line_bot import LinePushQuota
    from ..core import local_settings

    info = local_settings.get_line()
    info["pushQuota"] = LinePushQuota().status()
    info["webhookPath"] = "/webhook/line"
    return JSONResponse(info)


async def _api_user_line_save(request: Request):
    """Save or clear LINE Messaging API settings and hot-start/stop LineBot."""
    from ..channels.line_bot import LinePushQuota
    from ..core import local_settings

    body = await request.json() if await request.body() else {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    clear_flag = bool(body.get("clear"))
    kwargs: dict[str, Any] = {}

    if clear_flag:
        kwargs["channel_secret"] = ""
        kwargs["channel_access_token"] = ""
    else:
        raw_secret = body.get("channelSecret")
        raw_token = body.get("channelAccessToken")
        explicit_both_empty = (
            "channelSecret" in body
            and "channelAccessToken" in body
            and not str(raw_secret or "").strip()
            and not str(raw_token or "").strip()
        )
        if explicit_both_empty:
            kwargs["channel_secret"] = ""
            kwargs["channel_access_token"] = ""
        else:
            if isinstance(raw_secret, str) and raw_secret.strip():
                kwargs["channel_secret"] = raw_secret.strip()
            if isinstance(raw_token, str) and raw_token.strip():
                kwargs["channel_access_token"] = raw_token.strip()

    if "allowedUsers" in body:
        raw_allowed = body.get("allowedUsers")
        if isinstance(raw_allowed, str):
            kwargs["allowed_users"] = [u.strip() for u in raw_allowed.split(",") if u.strip()]
        elif isinstance(raw_allowed, list):
            kwargs["allowed_users"] = [str(u).strip() for u in raw_allowed if str(u).strip()]
        elif raw_allowed is None:
            kwargs["allowed_users"] = []
        else:
            return JSONResponse({"error": "allowedUsers must be a list or comma-separated string"}, status_code=400)

    if "publicBaseUrl" in body:
        pub = str(body.get("publicBaseUrl") or "").strip().rstrip("/")
        if pub and not pub.startswith("https://"):
            return JSONResponse(
                {"error": "publicBaseUrl must start with https:// (required by LINE for images/audio)"},
                status_code=400,
            )
        kwargs["public_base_url"] = pub

    if "monthlyPushCap" in body and body.get("monthlyPushCap") not in (None, ""):
        try:
            cap = int(body["monthlyPushCap"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "monthlyPushCap must be an integer"}, status_code=400)
        if cap < 0:
            return JSONResponse({"error": "monthlyPushCap must be >= 0"}, status_code=400)
        kwargs["monthly_push_cap"] = cap

    if kwargs:
        local_settings.set_line(**kwargs)

    info = local_settings.get_line()
    hot_status = "no_change"
    note = "LINE settings saved."
    try:
        stopped = await _stop_channel("line")
        if not info["configured"]:
            hot_status = "stopped" if stopped else "no_change"
            if clear_flag or stopped:
                note = "LINE credentials cleared."
        elif _provider is None:
            hot_status = "deferred_no_provider"
            note = "LINE settings saved. Add your LLM key, then the channel activates."
        else:
            started = await _maybe_start_channels()
            if "line" in started:
                hot_status = "started"
                note = "LINE channel active — point your Webhook URL to /webhook/line."
            else:
                hot_status = "no_change"
    except Exception as exc:
        logger.exception("[line] post-save flow failed: %s", exc)
        hot_status = "exception"

    info["pushQuota"] = LinePushQuota().status()
    info["webhookPath"] = "/webhook/line"
    return JSONResponse({"ok": True, **info, "hotStatus": hot_status, "note": note})


# ── LINE webhook & media serving ──────────────────────────────────────────────


def _get_active_line_bot():
    """Return the active LineBot instance, if one is running."""
    if _fastapi_app is not None:
        bot = getattr(_fastapi_app.state, "line_bot", None)
        if bot is not None:
            return bot
    for bot in _active_bots:
        if "line" in type(bot).__name__.lower():
            return bot
    return None


def _log_webhook_task_done(task: asyncio.Task) -> None:
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.exception("[LINE] Background webhook processing failed", exc_info=exc)


async def _webhook_line(request: Request):
    """Receive signed LINE Messaging API webhook events (POST /webhook/line)."""
    from ..channels.line_bot import verify_signature

    line_bot = _get_active_line_bot()
    secret_fn = getattr(config, "line_channel_secret", None)
    configured_secret = (
        secret_fn() if callable(secret_fn)
        else config.get_str("channels", "line", "channelSecret", env="LINE_CHANNEL_SECRET")
    )
    channel_secret = (getattr(line_bot, "channel_secret", "") if line_bot else "") or configured_secret

    if not channel_secret:
        return JSONResponse({"ok": False, "error": "LINE channel not configured"}, status_code=503)

    body = await request.body()
    signature = request.headers.get("x-line-signature")
    if not verify_signature(body, signature, channel_secret):
        return JSONResponse({"ok": False, "error": "Invalid signature"}, status_code=403)

    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)

    if not isinstance(payload, dict) or not payload.get("events"):
        return JSONResponse({"ok": True})

    if line_bot is None:
        logger.warning("[LINE] Webhook verified, but LineBot is not running (provider or token missing)")
        return JSONResponse({"ok": True, "queued": False})

    task = asyncio.create_task(line_bot.handle_webhook_payload(payload))
    task.add_done_callback(_log_webhook_task_done)
    return JSONResponse({"ok": True})


async def _serve_line_media(token: str):
    """Serve temporary registered LINE image/audio media by random token."""
    from ..channels.line_bot import get_media_store

    item = get_media_store().get(token)
    if item is None:
        raise HTTPException(status_code=404, detail="Media not found or expired")
    payload, media_type = item
    headers = {"Cache-Control": "private, max-age=300"}
    if isinstance(payload, Path):
        if not payload.is_file():
            raise HTTPException(status_code=404, detail="Media file not found")
        return FileResponse(payload, media_type=media_type, headers=headers)
    return Response(content=payload, media_type=media_type, headers=headers)



# ── Companion setup wizard ────────────────────────────────────────────────────

async def _api_setup_options():
    """Return the full option menu (labels + descriptions) for the wizard."""
    from .. import companion as comp
    from ..core import city as _city
    return JSONResponse({
        "options":      comp.OPTIONS,
        "fields":       list(comp.ALL_FIELDS),
        "trait_groups": comp.TRAIT_GROUPS,
        "traits_range": {"min": comp.TRAITS_MIN, "max": comp.TRAITS_MAX},
        "regions_by_country": _city.all_regions_by_country(),
    })


async def _api_setup_companion_get(request: Request):
    """Return the current tenant's saved companion choices, or null."""
    from .. import companion as comp
    return JSONResponse({"choices": comp.load_choices()})


async def _api_tools_list(request: Request):
    """Return the full tool catalog with this user's connection status."""
    from ..core import local_settings
    from . import tools_registry

    integrations = local_settings.get_integrations()
    return JSONResponse({
        "tools": [tools_registry.serialize_tool(t, integrations) for t in tools_registry.CATALOG]
    })


async def _api_tool_connect(name: str, request: Request):
    """Save credentials for an API-key tool into the local config."""
    from ..core import local_settings
    from . import tools_registry

    tool = tools_registry.find(name)
    if not tool:
        return JSONResponse({"error": "unknown tool"}, status_code=404)
    if tool.coming_soon:
        return JSONResponse({"error": "this integration is not yet available"}, status_code=400)
    if tool.auth_type != "api_key":
        return JSONResponse({"error": "this tool does not accept an API key"}, status_code=400)

    body = await request.json() if await request.body() else {}
    api_key = ((body or {}).get("api_key") or "").strip()
    if not api_key:
        return JSONResponse({"error": "api_key required"}, status_code=400)
    if len(api_key) < 8:
        return JSONResponse({"error": "that key looks too short"}, status_code=400)

    local_settings.set_integration(tool.name, {"api_key": api_key})
    _reset_agent()
    return JSONResponse({"ok": True, "name": tool.name, "status": "activated"})


async def _api_tool_disconnect(name: str, request: Request):
    from ..core import local_settings
    from . import tools_registry

    tool = tools_registry.find(name)
    if not tool:
        return JSONResponse({"error": "unknown tool"}, status_code=404)

    local_settings.set_integration(tool.name, None)
    _reset_agent()
    return JSONResponse({"ok": True, "name": tool.name, "status": "not_connected"})


async def _api_chat_history(limit: int = 50):
    """Return the user's recent user+assistant turns for the chat UI.

    Reads the local Markdown session store, so Telegram conversations and
    the web Chat tab share one history. Falls back to the legacy
    ``web:<uid>`` session file if the unified one is empty, to preserve
    history across the older session_id refactor.
    """
    from ..core.session_store import SessionStore
    store = SessionStore()
    primary = _session_id_for_current_user()
    messages = store.load(primary)

    # Fallback to legacy web-only session if the unified one is fresh
    if not messages:
        key = _tenant_cache_key()
        legacy = f"web:{key}"
        if legacy != primary:
            messages = store.load(legacy)

    # Strip system / tool messages; the UI only shows user + assistant
    visible = [m for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]

    cap = max(1, min(int(limit), 200))
    visible = visible[-cap:]

    return JSONResponse({
        "total": len(visible),
        "messages": [
            {"role": m["role"], "content": m["content"], "ts": m.get("_ts", "")}
            for m in visible
        ],
    })


async def _api_chat_greeting():
    """Return an opening greeting + starter chips if the chat session is empty."""
    from ..core import lang as _lang
    from ..core.first_meet import build_first_greeting, build_starter_chips
    from ..core.memory.emotional_graph import RelationshipStore
    from ..core.session_store import SessionStore

    store = SessionStore()
    primary = _session_id_for_current_user()
    messages = store.load(primary)
    visible = [m for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]

    agent = _get_agent()
    if visible:
        stage = "just_met"
        if agent is not None:
            try:
                stage = agent.memory.relationship.get_stage()
            except Exception:
                pass
        return JSONResponse({"greeting": "", "starters": [], "stage": stage})

    if agent is not None:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, agent.generate_first_greeting)
        return JSONResponse(result)

    # Fallback when LLM provider isn't configured yet
    is_th = _lang.is_thai()
    try:
        stage = RelationshipStore().get_stage()
    except Exception:
        stage = config.relationship_start_mode()
    greeting = build_first_greeting(
        stage=stage,
        bot_name=config.get_str("companion", "companionName", default=""),
        user_name=config.get_str("companion", "userName", default=""),
        is_thai=is_th,
        bot_hour=timectx.now_in_bot_tz().hour,
    )
    return JSONResponse({
        "greeting": greeting,
        "starters": build_starter_chips(stage, is_thai=is_th),
        "stage": stage,
    })


async def _api_setup_companion_save(request: Request):
    """Validate, persist, and regenerate identity files from wizard choices."""
    from .. import companion as comp

    body = await request.json()
    choices = (body or {}).get("choices") or {}

    try:
        cleaned = comp.apply_choices(choices)
    except comp.ChoiceError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("[setup/companion] save failed")
        return JSONResponse({"error": f"server error: {exc}"}, status_code=500)

    # Drop cached agents (web + SessionManager) so subsequent chats see the new persona/soul
    _reset_agent()
    try:
        from .. import server as _srv
        _srv.invalidate_sessions()
        _srv.reload_runtime_settings()
    except Exception:
        pass

    return JSONResponse({"ok": True, "choices": cleaned})


# ── REST API ──────────────────────────────────────────────────────────────────

def _is_secret_key(key: str) -> bool:
    """Return True if *key* names a credential/secret field."""
    return any(s in key.lower() for s in ("apikey", "token", "secret", "password"))


def _mask_secrets(obj: Any, _parent_key: str = "") -> Any:
    """Recursively mask values whose key contains 'apikey' or 'token'."""
    if isinstance(obj, dict):
        return {k: _mask_secrets(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_secrets(v) for v in obj]
    if isinstance(obj, str) and obj:
        if _is_secret_key(_parent_key):
            if len(obj) > 8:
                return obj[:4] + "*" * (len(obj) - 8) + obj[-4:]
            return "****"
    return obj


def _secret_keys_present(obj: Any, _parent_key: str = "") -> dict[str, str]:
    """Walk config and return a flat map of dotted-key → value for secret fields."""
    result: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            full = f"{_parent_key}.{k}" if _parent_key else k
            if isinstance(v, (dict, list)):
                result.update(_secret_keys_present(v, full))
            elif isinstance(v, str) and v:
                if _is_secret_key(k):
                    result[full] = v
    return result


_MASKED_PLACEHOLDER = "••••••••"


def _runtime_settings_status() -> dict[str, Any]:
    """Best-effort live runtime status for the web config UI."""
    try:
        from .. import server as _srv
        return _srv.get_runtime_settings_status()
    except Exception:
        return {}


async def _api_config_get():
    raw = config.as_dict()
    masked = _mask_secrets(copy.deepcopy(raw))
    cfg_path = config.config_path()

    # Build a list of which secret fields have a value set (without revealing them)
    secrets_set = {k: True for k in _secret_keys_present(raw)}

    return {
        "config": masked,
        "configPath": str(cfg_path) if cfg_path else None,
        "providerReady": _provider is not None,
        "secretsSet": secrets_set,
        "runtime": _runtime_settings_status(),
    }


def _deep_set(d: dict, keys: list[str], value: Any) -> None:
    """Set a value in a nested dict using a list of keys."""
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def _deep_get_raw(d: dict, keys: list[str]) -> Any:
    """Get a value from a nested dict using a list of keys."""
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _deep_merge_config(base: dict, patch: dict, _prefix: str = "") -> dict:
    """Recursively merge *patch* into *base*, preserving existing secrets."""
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge_config(base[k], v, f"{_prefix}.{k}" if _prefix else k)
        elif _is_secret_key(k):
            if v is None or v == "" or v == _MASKED_PLACEHOLDER or "****" in str(v):
                continue
            base[k] = v
        else:
            base[k] = v
    return base


def _clear_secret_paths(cfg: dict, paths: list[str]) -> None:
    """Clear explicitly requested secret dotted-paths (safety-gated to secret keys)."""
    for dotted in paths:
        if not isinstance(dotted, str) or not dotted.strip():
            continue
        keys = [part for part in dotted.strip().split(".") if part]
        if not keys or not _is_secret_key(keys[-1]):
            continue
        cur = cfg
        for k in keys[:-1]:
            cur = cur.get(k) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, dict) and keys[-1] in cur:
            cur[keys[-1]] = ""


def _validate_int_field(
    section: dict,
    key: str,
    label: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
    allow_none: bool = False,
) -> str | None:
    if key not in section:
        return None
    val = section[key]
    if val is None and allow_none:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        try:
            if isinstance(val, bool) or isinstance(val, float) and not val.is_integer():
                return f"{label} must be an integer."
            parsed = int(val)
        except (TypeError, ValueError):
            return f"{label} must be an integer."
    else:
        parsed = val
    if min_val is not None and parsed < min_val:
        return f"{label} must be >= {min_val}."
    if max_val is not None and parsed > max_val:
        return f"{label} must be <= {max_val}."
    section[key] = parsed
    return None


def _validate_float_field(
    section: dict,
    key: str,
    label: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> str | None:
    if key not in section:
        return None
    val = section[key]
    if isinstance(val, bool):
        return f"{label} must be a number."
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return f"{label} must be a number."
    if not math.isfinite(parsed):
        return f"{label} must be a finite number."
    if min_val is not None and parsed < min_val:
        return f"{label} must be >= {min_val}."
    if max_val is not None and parsed > max_val:
        return f"{label} must be <= {max_val}."
    section[key] = parsed
    return None


def _validate_config_dict(cfg: dict) -> str | None:
    """Validate numeric/format bounds on *cfg*. Returns error string or None."""
    proactive = cfg.get("proactive")
    if isinstance(proactive, dict):
        for err in (
            _validate_int_field(proactive, "quietStart", "proactive.quietStart", min_val=0, max_val=23),
            _validate_int_field(proactive, "quietEnd", "proactive.quietEnd", min_val=0, max_val=23),
            _validate_int_field(proactive, "maxDaily", "proactive.maxDaily", min_val=0),
            _validate_float_field(proactive, "probMin", "proactive.probMin", min_val=0.0, max_val=1.0),
            _validate_float_field(proactive, "probMax", "proactive.probMax", min_val=0.0, max_val=1.0),
            _validate_int_field(proactive, "chatId", "proactive.chatId", allow_none=True),
        ):
            if err:
                return err
        if "probMin" in proactive and "probMax" in proactive:
            if float(proactive["probMin"]) > float(proactive["probMax"]):
                return "proactive.probMin must be <= proactive.probMax."
        if "primaryChannel" in proactive and proactive["primaryChannel"] is not None:
            if isinstance(proactive["primaryChannel"], bool):
                return "proactive.primaryChannel must be 'all', 'telegram', or 'line'."
            pc = str(proactive["primaryChannel"]).strip().lower()
            if pc not in ("all", "telegram", "line"):
                return (
                    "proactive.primaryChannel must be 'all', 'telegram', or 'line', "
                    f"got {proactive['primaryChannel']!r}."
                )
            proactive["primaryChannel"] = pc

    selfie = cfg.get("selfie")
    if isinstance(selfie, dict):
        for err in (
            _validate_int_field(selfie, "maxDaily", "selfie.maxDaily", min_val=0),
            _validate_float_field(selfie, "proactiveProbability", "selfie.proactiveProbability", min_val=0.0, max_val=1.0),
            _validate_int_field(selfie, "chatId", "selfie.chatId", allow_none=True),
        ):
            if err:
                return err
        if "schedule" in selfie and selfie["schedule"] is not None:
            sched = selfie["schedule"]
            if not isinstance(sched, list):
                return "selfie.schedule must be a list of HH:MM times."
            normalized: list[str] = []
            seen: set[str] = set()
            for item in sched:
                if not isinstance(item, str) or ":" not in item:
                    return f"Invalid selfie.schedule time: {item!r} (expected HH:MM)."
                hh_s, _, mm_s = item.strip().partition(":")
                if not (hh_s.isdigit() and mm_s.isdigit()):
                    return f"Invalid selfie.schedule time: {item!r} (expected HH:MM)."
                hh, mm = int(hh_s), int(mm_s)
                if not (0 <= hh <= 23 and 0 <= mm <= 59):
                    return f"Invalid selfie.schedule time: {item!r} (hour 00–23, minute 00–59)."
                slot = f"{hh:02d}:{mm:02d}"
                if slot not in seen:
                    seen.add(slot)
                    normalized.append(slot)
            selfie["schedule"] = normalized

    memory = cfg.get("memory")
    if isinstance(memory, dict):
        for err in (
            _validate_int_field(memory, "overnightHour", "memory.overnightHour", min_val=0, max_val=23),
            _validate_int_field(memory, "overnightArchiveDays", "memory.overnightArchiveDays", min_val=0),
        ):
            if err:
                return err

    storage = cfg.get("storage")
    if isinstance(storage, dict):
        for err in (
            _validate_int_field(storage, "eventsRetentionDays", "storage.eventsRetentionDays", min_val=0),
            _validate_int_field(storage, "turnsRetentionDays", "storage.turnsRetentionDays", min_val=0),
        ):
            if err:
                return err

    concurrency = cfg.get("concurrency")
    if isinstance(concurrency, dict):
        err = _validate_int_field(concurrency, "maxAgents", "concurrency.maxAgents", min_val=1)
        if err:
            return err

    heartbeat = cfg.get("heartbeat")
    if isinstance(heartbeat, dict):
        for err in (
            _validate_int_field(heartbeat, "intervalSec", "heartbeat.intervalSec", min_val=5),
            _validate_int_field(heartbeat, "alertChatId", "heartbeat.alertChatId", allow_none=True),
        ):
            if err:
                return err

    quota = cfg.get("quota")
    if isinstance(quota, dict):
        for err in (
            _validate_int_field(quota, "diskMb", "quota.diskMb", min_val=0),
            _validate_int_field(quota, "dailyMessages", "quota.dailyMessages", min_val=0),
            _validate_int_field(quota, "dailyPhotos", "quota.dailyPhotos", min_val=0),
        ):
            if err:
                return err

    agent_cfg = cfg.get("agent")
    if isinstance(agent_cfg, dict):
        for err in (
            _validate_int_field(agent_cfg, "autoCompactThreshold", "agent.autoCompactThreshold", min_val=0),
            _validate_int_field(agent_cfg, "maxParallelSkills", "agent.maxParallelSkills", min_val=1),
        ):
            if err:
                return err
        if "idleOnlyCompaction" in agent_cfg and not isinstance(agent_cfg["idleOnlyCompaction"], bool):
            return "agent.idleOnlyCompaction must be a boolean."

    channels = cfg.get("channels")
    if isinstance(channels, dict):
        tg = channels.get("telegram")
        if isinstance(tg, dict):
            err = _validate_int_field(
                tg, "voiceReplyMaxChars", "channels.telegram.voiceReplyMaxChars", min_val=0,
            )
            if err:
                return err
            if "allowedUsers" in tg and tg["allowedUsers"] is not None:
                if not isinstance(tg["allowedUsers"], list):
                    return "channels.telegram.allowedUsers must be a list of integers."
                parsed_users: list[int] = []
                for u in tg["allowedUsers"]:
                    if isinstance(u, bool):
                        return "channels.telegram.allowedUsers entries must be integers."
                    try:
                        parsed_users.append(int(u))
                    except (TypeError, ValueError):
                        return f"Invalid Telegram user ID: {u!r}."
                tg["allowedUsers"] = parsed_users

        line = channels.get("line")
        if isinstance(line, dict):
            for err in (
                _validate_float_field(line, "imageDebounceSec", "channels.line.imageDebounceSec", min_val=0.0),
                _validate_float_field(line, "textDebounceSec", "channels.line.textDebounceSec", min_val=0.0),
                _validate_int_field(line, "monthlyPushCap", "channels.line.monthlyPushCap", min_val=0),
            ):
                if err:
                    return err
            if "sendStickers" in line and not isinstance(line["sendStickers"], bool):
                return "channels.line.sendStickers must be a boolean."
            if "burstMode" in line and line["burstMode"] is not None:
                bm = str(line["burstMode"]).strip().lower()
                if bm not in ("economy", "realistic"):
                    return f"channels.line.burstMode must be 'economy' or 'realistic', got {line['burstMode']!r}."
                line["burstMode"] = bm

    web_cfg = cfg.get("web")
    if isinstance(web_cfg, dict):
        err = _validate_float_field(web_cfg, "textDebounceSec", "web.textDebounceSec", min_val=0.0)
        if err:
            return err
        if "burstPacing" in web_cfg and not isinstance(web_cfg["burstPacing"], bool):
            return "web.burstPacing must be a boolean."

    tts_cfg = cfg.get("tts")
    if isinstance(tts_cfg, dict):
        if "voiceSurprise" in tts_cfg and not isinstance(tts_cfg["voiceSurprise"], bool):
            return "tts.voiceSurprise must be a boolean."
        for err in (
            _validate_float_field(
                tts_cfg, "voiceSurpriseCooldownHours", "tts.voiceSurpriseCooldownHours", min_val=1.0,
            ),
            _validate_int_field(
                tts_cfg, "voiceSurpriseMaxChars", "tts.voiceSurpriseMaxChars", min_val=40,
            ),
        ):
            if err:
                return err

    if isinstance(proactive, dict) and "dReflection" in proactive:
        if not isinstance(proactive["dReflection"], bool):
            return "proactive.dReflection must be a boolean."

    life_cfg = cfg.get("life")
    if isinstance(life_cfg, dict):
        for key in ("busyMode", "humanImperfection"):
            if key in life_cfg and not isinstance(life_cfg[key], bool):
                return f"life.{key} must be a boolean."

    comp_cfg = cfg.get("companion")
    if isinstance(comp_cfg, dict) and "syncClockWithUser" in comp_cfg:
        if not isinstance(comp_cfg["syncClockWithUser"], bool):
            return "companion.syncClockWithUser must be a boolean."

    rel = cfg.get("relationship")
    if isinstance(rel, dict):
        sm = rel.get("startMode")
        if sm is not None and sm not in ("just_met", "dating"):
            return f"relationship.startMode must be 'just_met' or 'dating', got {sm!r}."
        pc = rel.get("pacing")
        if pc is not None and pc not in ("fast", "balanced", "slow_burn"):
            return f"relationship.pacing must be 'fast', 'balanced', or 'slow_burn', got {pc!r}."
        cs = rel.get("conflictSensitivity")
        if cs is not None and cs not in ("gentle", "realistic", "sensitive"):
            return f"relationship.conflictSensitivity must be 'gentle', 'realistic', or 'sensitive', got {cs!r}."

    return None


async def _api_config_save(request: Request):
    """Save configuration to herandhim.json, validate, and hot-reload runtime.

    Accepts either:
      - ``{"patch": {...}, "clearSecrets": [...]}`` (deep-merged onto existing config)
      - ``{"config": {...}}`` (legacy full-object save; preserves masked secrets)
    """
    global _provider

    try:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    existing = config.as_dict()
    patch = body.get("patch")
    clear_secrets = body.get("clearSecrets") or []
    touched_telegram = False
    touched_line = False

    if isinstance(patch, dict):
        new_config = _deep_merge_config(copy.deepcopy(existing), patch)
        if isinstance(clear_secrets, list):
            _clear_secret_paths(new_config, clear_secrets)
        channels_patch = patch.get("channels")
        if isinstance(channels_patch, dict):
            touched_telegram = "telegram" in channels_patch
            touched_line = "line" in channels_patch
    else:
        new_config = body.get("config")
        if not isinstance(new_config, dict):
            return JSONResponse({"ok": False, "error": "Invalid config object."}, status_code=400)
        # Merge: for any secret field that is still the placeholder or empty,
        # keep the original value from the current config.
        existing_secrets = _secret_keys_present(existing)
        for dotted_key, original_value in existing_secrets.items():
            keys = dotted_key.split(".")
            incoming = _deep_get_raw(new_config, keys)
            if incoming is None or incoming == "" or incoming == _MASKED_PLACEHOLDER or "****" in str(incoming):
                _deep_set(new_config, keys, original_value)
        touched_telegram = True
        touched_line = True

    validation_error = _validate_config_dict(new_config)
    if validation_error:
        return JSONResponse({"ok": False, "error": validation_error}, status_code=400)

    if isinstance(patch, dict):
        comp_patch = patch.get("companion")
        persona_patch = patch.get("persona")
        explicit_persona_tz = isinstance(persona_patch, dict) and "timezone" in persona_patch
        if isinstance(comp_patch, dict) and "syncClockWithUser" in comp_patch and not explicit_persona_tz:
            comp_cfg = new_config.get("companion") or {}
            from .. import companion as comp
            merged_for_tz = {
                **comp_cfg,
                "userTimezone": (new_config.get("user") or {}).get("timezone") or comp_cfg.get("userTimezone") or "",
                "userLanguage": comp_cfg.get("userLanguage") or (new_config.get("agent") or {}).get("language") or "en",
            }
            user_tz = comp.resolve_user_timezone_from_choices(merged_for_tz)
            if user_tz:
                new_config.setdefault("user", {})["timezone"] = user_tz
            new_config.setdefault("persona", {})["timezone"] = comp.resolve_bot_timezone_from_choices(
                merged_for_tz, user_tz=user_tz,
            )

    cfg_path = config.config_path()
    if cfg_path is None:
        cfg_path = config.HERANDHIM_HOME / "herandhim.json"

    try:
        from ..core.jsonl_utils import atomic_write_json
        atomic_write_json(cfg_path, new_config)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"Write failed: {exc}"}, status_code=500)

    config.load(str(cfg_path), force=True)
    logger.info("[Web] Config saved to %s", cfg_path)

    rel_cfg = new_config.get("relationship")
    if isinstance(rel_cfg, dict) and rel_cfg.get("startMode") in ("just_met", "dating"):
        try:
            from ..core.memory.emotional_graph import RelationshipStore
            affect_dir = config.HERANDHIM_HOME / "context" / "affect"
            rel_store = RelationshipStore(str(affect_dir))
            if not rel_store.get_progression_state().get("active_days"):
                rel_store.reset_for_start_mode(rel_cfg["startMode"])
        except Exception:
            pass

    _reset_agent()
    if _build_provider_fn:
        try:
            _provider = _build_provider_fn()
            logger.info("[Web] Provider rebuilt successfully.")
        except Exception as exc:
            logger.warning("[Web] Provider rebuild failed: %s", exc)
            _provider = None

    if touched_telegram and any("telegram" in type(b).__name__.lower() for b in _active_bots):
        await _stop_channel("telegram")
    if touched_line and (
        any("line" in type(b).__name__.lower() for b in _active_bots)
        or (_fastapi_app is not None and getattr(_fastapi_app.state, "line_bot", None) is not None)
    ):
        await _stop_channel("line")

    channels_started = await _maybe_start_channels()

    runtime_reloaded: dict[str, Any] = {}
    try:
        from .. import server as _srv
        _srv.invalidate_sessions()
        runtime_reloaded = _srv.reload_runtime_settings(provider=_provider)
    except Exception as exc:
        logger.warning("[Web] Runtime settings reload skipped/failed: %s", exc)

    return {
        "ok": True,
        "configPath": str(cfg_path),
        "providerReady": _provider is not None,
        "channelsStarted": channels_started,
        "runtime": _runtime_settings_status(),
        "reloaded": runtime_reloaded,
    }


async def _api_skills():
    agent = _get_agent()
    if agent is None:
        try:
            pkg_templates = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "templates", "skills",
            )
            skills_dirs = [pkg_templates, os.path.join(str(config.HERANDHIM_HOME), "context", "skills")]
            skills_dirs = [d for d in skills_dirs if os.path.isdir(d)]
            registry = SkillRegistry(skills_dirs=skills_dirs)
            skills_meta = registry.discover()
        except Exception:
            return {"total": 0, "categories": {}}
    else:
        registry = agent._registry
        skills_meta = registry.discover()

    categories: dict[str, list] = {}
    for sm in skills_meta:
        cat = sm.category or "uncategorised"
        categories.setdefault(cat, []).append({
            "name": sm.name,
            "description": sm.description,
            "category": cat,
            "path": sm.path,
            "emoji": sm.emoji,
        })

    cat_meta = {}
    for cat_key, cat_obj in registry.categories.items():
        cat_meta[cat_key] = {
            "name": cat_obj.name,
            "description": cat_obj.description,
            "emoji": cat_obj.emoji,
        }

    return {"total": len(skills_meta), "categories": categories, "categoryMeta": cat_meta}


async def _api_status():
    uptime = int(time.time() - _start_time)
    provider_name = config.get_str("llm", "provider", env="LLM_PROVIDER", default="deepseek")

    life_status: dict[str, Any] = {}
    try:
        from ..core import life_sim
        life_status = life_sim.get_current_activity()
    except Exception:
        life_status = {}

    agent = _get_agent()
    if agent is None:
        return {
            "provider": "Not configured",
            "providerName": provider_name,
            "providerReady": False,
            "skillsLoaded": 0,
            "skillsTotal": 0,
            "memoryCount": 0,
            "historyLength": 0,
            "compactionCount": 0,
            "uptimeSeconds": uptime,
            "webSearchEnabled": False,
            "lifeStatus": life_status,
        }

    # Per-tenant session store: SessionStore() reads HERANDHIM_HOME, which is
    # already scoped to this install.
    session_file = SessionStore()._path(_session_id_for_current_user())
    return {
        "provider": type(agent.provider).__name__,
        "providerName": provider_name,
        "providerReady": True,
        "skillsLoaded": len(agent.loaded_skill_names),
        "skillsTotal": len(agent._registry.discover()),
        "memoryCount": len(agent.memory.list_all()),
        "historyLength": len(agent.messages),
        "compactionCount": agent.compaction_count,
        "uptimeSeconds": uptime,
        "webSearchEnabled": agent._web_search_enabled,
        "sessionFile": session_file,
        "sessionPersistent": True,
        "lifeStatus": life_status,
    }



async def _api_memories(limit: int = 200):
    """Return the most recent N memory entries with timestamps.

    Each entry: ``{"key": str, "value": str, "updated": "YYYY-MM-DD HH:MM:SS"}``
    Sorted by ``updated`` desc (newest first). Default cap = 200 to keep the
    payload small.
    """
    agent = _get_agent()
    if agent is not None:
        # MemoryStorage keeps {key: {value, updated}} — use list_entries() so
        # updates written by LINE/Telegram are synced from disk.
        raw = agent.memory.storage.list_entries()
    else:
        from ..core.memory.storage import MemoryStorage
        mem_dir = config.get("memory", "dir", env="HERANDHIM_MEMORY_DIR")
        raw = MemoryStorage(mem_dir).list_entries()
    entries = [
        {"key": k, "value": str(v.get("value", "")), "updated": v.get("updated", "")}
        for k, v in raw.items()
    ]
    # Sort newest first; missing/empty timestamps sink to the bottom.
    entries.sort(key=lambda e: e["updated"] or "", reverse=True)

    capped = entries[: max(1, min(int(limit), 500))]
    return {"total": len(entries), "shown": len(capped), "entries": capped}


async def _api_identity():
    """Return soul, persona content, and the full tool list."""
    from ..core.tools import (
        CRON_TOOLS,
        KNOWLEDGE_TOOL,
        MEMORY_TOOLS,
        META_SKILL_TOOLS,
        PRIMITIVE_TOOLS,
        SKILL_TOOLS,
        WEB_SEARCH_TOOL,
    )

    def _read_md(directory: str, preferred: str | None = None) -> str | None:
        p = Path(directory)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
        if p.is_dir():
            if preferred:
                pref_file = p / preferred
                if pref_file.is_file():
                    return pref_file.read_text(encoding="utf-8").strip()
            for f in sorted(p.iterdir()):
                if f.suffix in (".md", ".txt") and f.is_file():
                    return f.read_text(encoding="utf-8").strip()
        return None

    home = config.HERANDHIM_HOME
    soul = _read_md(str(home / "context" / "soul"), preferred="SOUL.md")
    persona = _read_md(str(home / "context" / "persona"), preferred="persona.md")
    tools_notes = _read_md(str(home / "context" / "tools"), preferred="TOOLS.md")
    index_file = home / "context" / "memory" / "INDEX.md"
    index_content = None
    if index_file.is_file():
        try:
            index_content = index_file.read_text(encoding="utf-8").strip()
        except OSError:
            pass

    def _tool_info(schema: dict) -> dict:
        fn = schema.get("function", {})
        return {"name": fn.get("name", ""), "description": fn.get("description", "")}

    tools = []
    tool_groups = [
        ("Primitive", PRIMITIVE_TOOLS),
        ("Skills", SKILL_TOOLS),
        ("Meta", META_SKILL_TOOLS),
        ("Memory", MEMORY_TOOLS),
        ("Cron", CRON_TOOLS),
    ]
    run_command_on = config.run_command_enabled()
    for group, schemas in tool_groups:
        for s in schemas:
            info = _tool_info(s)
            if info["name"] == "run_command" and not run_command_on:
                continue
            info["group"] = group
            tools.append(info)

    tools.append({**_tool_info(WEB_SEARCH_TOOL), "group": "Search"})
    tools.append({**_tool_info(KNOWLEDGE_TOOL), "group": "Knowledge"})

    return {
        "soul": soul,
        "persona": persona,
        "toolsNotes": tools_notes,
        "indexContent": index_content,
        "soulConfigured": soul is not None,
        "personaConfigured": persona is not None,
        "toolsNotesConfigured": tools_notes is not None,
        "indexConfigured": index_content is not None,
        "tools": tools,
    }


async def _api_save_soul(request: Request):
    """Save soul content to context/soul/SOUL.md and reload agent identity."""
    try:
        body = await request.json()
        content = body.get("content", "").strip()
        if not content:
            return JSONResponse({"ok": False, "error": "Content cannot be empty."}, status_code=400)

        soul_dir = config.HERANDHIM_HOME / "context" / "soul"
        soul_dir.mkdir(parents=True, exist_ok=True)
        soul_file = soul_dir / "SOUL.md"
        soul_file.write_text(content + "\n", encoding="utf-8")
        logger.info("[Web] Soul saved to %s", soul_file)

        _reload_agent_identity()
        return {"ok": True, "path": str(soul_file)}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def _api_save_persona(request: Request):
    """Save persona content to context/persona/persona.md and reload agent identity."""
    try:
        body = await request.json()
        content = body.get("content", "").strip()
        if not content:
            return JSONResponse({"ok": False, "error": "Content cannot be empty."}, status_code=400)

        persona_dir = config.HERANDHIM_HOME / "context" / "persona"
        persona_dir.mkdir(parents=True, exist_ok=True)
        persona_file = persona_dir / "persona.md"
        persona_file.write_text(content + "\n", encoding="utf-8")
        logger.info("[Web] Persona saved to %s", persona_file)

        _reload_agent_identity()
        return {"ok": True, "path": str(persona_file)}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def _api_get_tools_notes():
    """Return the current TOOLS.md content."""
    tools_dir = config.HERANDHIM_HOME / "context" / "tools"
    content = None
    if tools_dir.is_dir():
        for f in sorted(tools_dir.iterdir()):
            if f.suffix in (".md", ".txt") and f.is_file():
                content = f.read_text(encoding="utf-8").strip()
                break
    elif tools_dir.is_file():
        content = tools_dir.read_text(encoding="utf-8").strip()
    return {"ok": True, "content": content}


async def _api_save_tools_notes(request: Request):
    """Save TOOLS.md content and reload agent identity."""
    try:
        body = await request.json()
        content = body.get("content", "").strip()

        tools_dir = config.HERANDHIM_HOME / "context" / "tools"
        tools_dir.mkdir(parents=True, exist_ok=True)
        tools_file = tools_dir / "TOOLS.md"
        tools_file.write_text(content + "\n", encoding="utf-8")
        logger.info("[Web] TOOLS.md saved to %s", tools_file)

        _reload_agent_identity()
        return {"ok": True, "path": str(tools_file)}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def _api_get_index():
    """Return the INDEX.md curated system info content."""
    index_path = config.HERANDHIM_HOME / "context" / "memory" / "INDEX.md"
    content = ""
    if index_path.is_file():
        try:
            content = index_path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return {"content": content, "path": str(index_path)}


async def _api_save_index(request: Request):
    """Save INDEX.md content and refresh agent memory."""
    try:
        body = await request.json()
        content = body.get("content", "").strip()
        index_dir = config.HERANDHIM_HOME / "context" / "memory"
        index_dir.mkdir(parents=True, exist_ok=True)
        index_file = index_dir / "INDEX.md"
        index_file.write_text(content + "\n", encoding="utf-8")
        logger.info("[Web] INDEX.md saved to %s", index_file)

        agent = _get_agent()
        if agent is not None:
            agent.memory.storage._load()
            agent._init_system_prompt()
        try:
            from .. import server as _srv
            _srv.reload_sessions_identity(reload_memory_index=True)
        except Exception:
            pass

        return {"ok": True, "path": str(index_file)}
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=500
        )


async def _api_transcribe(request: Request):
    """Transcribe audio (Deepgram or local faster-whisper) and return transcript."""
    from ..core.stt import no_key_message, transcribe_bytes_async

    content_type = request.headers.get("content-type", "audio/webm")
    body = await request.body()
    if not body:
        return JSONResponse({"ok": False, "error": "No audio data received."}, status_code=400)

    try:
        transcript = await transcribe_bytes_async(body, content_type)
    except Exception as exc:
        logger.warning("[Web] STT error: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    if transcript is None:
        return JSONResponse({"ok": False, "error": no_key_message()}, status_code=400)

    return {"ok": True, "transcript": transcript}






async def _maybe_start_channels() -> list[str]:
    """Start channels whose tokens are now configured but not yet running."""
    global _active_bots
    if _provider is None:
        return []

    wanted = []
    tg_token = config.get_str("channels", "telegram", "token", default="")
    if tg_token:
        wanted.append("telegram")
    if config.line_channel_secret() and config.line_channel_access_token():
        wanted.append("line")
    dc_token = config.get_str("channels", "discord", "token", default="")
    if dc_token:
        wanted.append("discord")
    wa_phone = config.get_str("channels", "whatsapp", "phoneNumberId", default="")
    wa_token = config.get_str("channels", "whatsapp", "token", default="")
    if wa_phone and wa_token:
        wanted.append("whatsapp")

    if not wanted:
        return []

    running_types = set()
    for bot in _active_bots:
        cls_name = type(bot).__name__.lower()
        if "telegram" in cls_name:
            running_types.add("telegram")
        elif "line" in cls_name:
            running_types.add("line")
        elif "discord" in cls_name:
            running_types.add("discord")
        elif "whatsapp" in cls_name:
            running_types.add("whatsapp")

    to_start = [ch for ch in wanted if ch not in running_types]
    if not to_start:
        return list(running_types)

    try:
        from ..server import start_channels
        new_bots = await start_channels(_provider, to_start, fastapi_app=_fastapi_app)
        _active_bots.extend(new_bots)
        started_types = set(running_types)
        for bot in new_bots:
            cls_name = type(bot).__name__.lower()
            for ch in ("telegram", "line", "discord", "whatsapp"):
                if ch in cls_name:
                    started_types.add(ch)
        return [ch for ch in wanted if ch in started_types]
    except Exception as exc:
        logger.warning("[Web] Channel start failed: %s", exc)
        return list(running_types)


async def _stop_channel(channel_name: str) -> bool:
    """Stop all active bot instances matching *channel_name* without touching others."""
    global _active_bots
    target = channel_name.lower()
    remaining: list = []
    stopped = False
    for bot in _active_bots:
        if target in type(bot).__name__.lower():
            if hasattr(bot, "stop_async"):
                try:
                    await bot.stop_async()
                except Exception:
                    pass
            stopped = True
        else:
            remaining.append(bot)
    _active_bots = remaining
    if target == "line" and _fastapi_app is not None:
        _fastapi_app.state.line_bot = None
    return stopped


async def _stop_channels() -> bool:
    """Stop all running channel bots in-process. Returns True if any stopped."""
    global _active_bots
    stopped = False
    for bot in _active_bots:
        if hasattr(bot, "stop_async"):
            try:
                await bot.stop_async()
                stopped = True
            except Exception:
                pass
    _active_bots = []
    if _fastapi_app is not None:
        _fastapi_app.state.line_bot = None
    return stopped


async def _api_channels_status():
    """Return status of messaging channels."""
    channels = []
    for bot in _active_bots:
        cls_name = type(bot).__name__
        if "Telegram" in cls_name:
            ch_type = "telegram"
        elif "Line" in cls_name:
            ch_type = "line"
        elif "Discord" in cls_name:
            ch_type = "discord"
        elif "WhatsApp" in cls_name:
            ch_type = "whatsapp"
        else:
            ch_type = cls_name
        channels.append({"type": ch_type, "running": True})

    running_types = {c["type"] for c in channels}

    tg_token = config.get_str("channels", "telegram", "token", default="")
    line_ready = bool(config.line_channel_secret() and config.line_channel_access_token())
    dc_token = config.get_str("channels", "discord", "token", default="")
    wa_phone = config.get_str("channels", "whatsapp", "phoneNumberId", default="")
    wa_token = config.get_str("channels", "whatsapp", "token", default="")

    if tg_token and "telegram" not in running_types:
        channels.append({"type": "telegram", "running": False, "tokenSet": True})
    if line_ready and "line" not in running_types:
        channels.append({"type": "line", "running": False, "tokenSet": True})
    if dc_token and "discord" not in running_types:
        channels.append({"type": "discord", "running": False, "tokenSet": True})
    if wa_phone and wa_token and "whatsapp" not in running_types:
        channels.append({"type": "whatsapp", "running": False, "tokenSet": True})

    return {"channels": channels}


async def _api_channels_restart(request: Request):
    """Stop and restart all configured channels."""
    await _stop_channels()

    started = await _maybe_start_channels()
    return {"ok": True, "channels": started}


def _reload_agent_identity() -> None:
    """Re-read soul/persona/tools from disk without dropping the conversation.

    Editing her identity shouldn't cost you the thread you're in the middle
    of, so this rebuilds the system prompt in place rather than resetting.
    """
    agent = _agents.get(_tenant_cache_key())
    if agent is not None:
        from ..core.agent import _load_text_dir_or_file
        home = config.HERANDHIM_HOME
        agent.soul_instruction = _load_text_dir_or_file(
            str(home / "context" / "soul"), label="Soul"
        )
        agent.persona_instruction = _load_text_dir_or_file(
            str(home / "context" / "persona"), label="Persona"
        )
        agent.tools_notes = _load_text_dir_or_file(
            str(home / "context" / "tools"), label="Tools"
        )
        agent._needs_onboarding = False
        agent._init_system_prompt()
    try:
        from .. import server as _srv
        _srv.reload_sessions_identity()
    except Exception:
        pass


# ── Files management ──────────────────────────────────────────────────────────

async def _api_clear_files(request: Request):
    """Delete all downloaded/generated files."""
    count = config.clear_files()
    return JSONResponse({"ok": True, "cleared": count})


async def _api_list_files(request: Request):
    """List files in the shared files directory."""
    d = config.files_dir()
    files = []
    for entry in sorted(d.iterdir()):
        if entry.is_file():
            files.append({
                "name": entry.name,
                "size": entry.stat().st_size,
                "modified": entry.stat().st_mtime,
            })
    return JSONResponse({"files": files, "dir": str(d)})


# ── Web file sender ───────────────────────────────────────────────────────────

def _register_web_file_sender(loop: asyncio.AbstractEventLoop, ws: WebSocket) -> None:
    """Register a sync callback so the Agent can push file-download links to the web UI."""
    from ..core.tools import set_file_sender

    def _sender(path: str, caption: str = "") -> None:
        import base64 as _b64

        name = os.path.basename(path)
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            data = _b64.b64encode(fh.read()).decode()

        async def _push():
            try:
                await ws.send_json({
                    "type": "file",
                    "filename": name,
                    "size": size,
                    "caption": caption,
                    "data": data,
                })
            except Exception as exc:
                logger.warning("[Web] send_file via WS failed: %s", exc)

        future = asyncio.run_coroutine_threadsafe(_push(), loop)
        future.result(timeout=60)

    set_file_sender(_session_id_for_current_user(), _sender)


# ── WebSocket Chat ────────────────────────────────────────────────────────────

async def _ws_chat(websocket: WebSocket):
    await websocket.accept()
    logger.info("[Web] WebSocket client connected")

    def _parse_ws_payload(raw_text: str) -> tuple[str, str | None, str | None]:
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict):
                return (
                    str(payload.get("message", "") or "").strip(),
                    payload.get("image"),
                    payload.get("clientTimezone"),
                )
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass
        return raw_text.strip(), None, None

    queued_raw: str | None = None

    try:
        while True:
            if queued_raw is not None:
                data = queued_raw
                queued_raw = None
            else:
                data = await websocket.receive_text()
            message, image_data, client_tz = _parse_ws_payload(data)

            if not message and not image_data:
                continue

            # Inbound multi-bubble text debounce (3.5): coalesce rapid
            # plain-text bubbles sent back-to-back into a single turn.
            debounce_sec = config.web_text_debounce_sec()
            if debounce_sec > 0 and message and not image_data and not message.startswith("/"):
                burst_texts = [message]
                while len(burst_texts) < 6:
                    try:
                        nxt_raw = await asyncio.wait_for(
                            websocket.receive_text(), timeout=debounce_sec,
                        )
                    except asyncio.TimeoutError:
                        break
                    nxt_msg, nxt_img, nxt_tz = _parse_ws_payload(nxt_raw)
                    if nxt_tz:
                        client_tz = nxt_tz
                    if not nxt_msg and not nxt_img:
                        continue
                    if nxt_img or nxt_msg.startswith("/"):
                        queued_raw = nxt_raw
                        break
                    burst_texts.append(nxt_msg)
                message = "\n".join(burst_texts)

            # Bind the user's timezone for this turn so the agent's volatile
            # context shows their local time, not the server's UTC clock.
            if client_tz:
                timectx.set_current_timezone(client_tz)

            # Photo with no text: queue it and don't call the LLM yet. The
            # next text turn will pop the queue and send everything together,
            # so the agent answers in one shot once the user explains what
            # they want done with the image.
            if image_data and not message:
                agent_for_queue = _get_agent()
                if agent_for_queue is not None:
                    n = agent_for_queue.queue_attachment(
                        {"type": "image_url", "image_url": {"url": image_data}},
                    )
                    await websocket.send_json({
                        "type": "pending",
                        "content": f"📎 got it — {n} image(s) waiting. tell me what you'd like me to do with them.",
                    })
                continue

            agent = _get_agent()

            if message == "/status":
                status = await _api_status()
                await websocket.send_json({"type": "response", "content": json.dumps(status, indent=2)})
                continue

            if message == "/clear":
                SessionStore().delete(_session_id_for_current_user())
                if agent is not None:
                    async with _get_chat_lock():
                        agent.clear_history()
                await websocket.send_json({"type": "response", "content": "Chat history cleared. Agent is still active with all skills and memory intact."})
                continue

            if agent is None:
                await websocket.send_json({
                    "type": "error",
                    "content": "LLM provider is not configured yet. Go to the Config tab and set your API key, then save.",
                })
                continue

            if message.startswith("/compact"):
                hint = message[len("/compact"):].strip() or None
                loop = asyncio.get_running_loop()
                async with _get_chat_lock():
                    result = await loop.run_in_executor(
                        None, lambda: agent.compact(instruction=hint)
                    )
                await websocket.send_json({"type": "response", "content": result})
                continue

            lock = _get_chat_lock()
            if lock.locked():
                await websocket.send_json({"type": "thinking", "content": "Processing previous message\u2026"})
            else:
                await websocket.send_json({"type": "thinking", "content": ""})

            loop = asyncio.get_event_loop()

            _register_web_file_sender(loop, websocket)

            try:
                token_queue: asyncio.Queue[str | None] = asyncio.Queue()

                def _on_token(text: str) -> None:
                    loop.call_soon_threadsafe(token_queue.put_nowait, text)

                async def _stream_tokens() -> None:
                    while True:
                        tok = await token_queue.get()
                        if tok is None:
                            break
                        try:
                            await websocket.send_json(
                                {"type": "stream", "content": tok}
                            )
                        except Exception:
                            break

                is_companion = bool(
                    getattr(agent, "soul_instruction", "") or getattr(agent, "persona_instruction", "")
                )
                use_burst_pacing = is_companion and config.web_burst_pacing()

                async with lock:
                    # Build multimodal input — combine any queued images (from
                    # earlier image-only turns) with the new turn's content.
                    queued = agent.consume_attachments()
                    attachments = list(queued)
                    if image_data:
                        attachments.append(
                            {"type": "image_url", "image_url": {"url": image_data}}
                        )

                    if attachments:
                        chat_input = [
                            {"type": "text", "text": message or "What is in this image?"},
                            *attachments,
                        ]
                    else:
                        chat_input = message or ""

                    stream_task = asyncio.create_task(_stream_tokens()) if not use_burst_pacing else None
                    try:
                        # contextvars (the timezone binding) don't
                        # propagate into executor threads — copy the current
                        # context so the agent's storage writes and volatile
                        # clock resolve to the right tenant, not _single.
                        ctx = contextvars.copy_context()
                        token_cb = None if use_burst_pacing else _on_token
                        response = await loop.run_in_executor(
                            None,
                            lambda: ctx.run(agent.chat_stream, chat_input, token_cb),
                        )
                    finally:
                        if stream_task is not None:
                            loop.call_soon_threadsafe(
                                token_queue.put_nowait, None
                            )
                            await stream_task
                if response and use_burst_pacing:
                    from ..core.humanize import estimate_typing_seconds, split_burst
                    raw_pace = getattr(getattr(agent, "_last_influence_hints", None), "typing_pace_multiplier", 1.0)
                    pace_mult = float(raw_pace) if isinstance(raw_pace, (int, float)) else 1.0
                    parts = split_burst(response)
                    if len(parts) > 1:
                        for idx, part in enumerate(parts):
                            if idx > 0:
                                await websocket.send_json({"type": "thinking", "content": ""})
                                await asyncio.sleep(estimate_typing_seconds(part, pace_multiplier=pace_mult))
                            await websocket.send_json({
                                "type": "bubble",
                                "content": part,
                                "index": idx,
                                "total": len(parts),
                            })
                        await websocket.send_json({
                            "type": "response",
                            "content": response,
                            "bubbles": parts,
                        })
                        continue

                await websocket.send_json(
                    {"type": "response", "content": response}
                )
            except Exception as exc:
                logger.exception("[Web] Chat error")
                await websocket.send_json({"type": "error", "content": str(exc)})

    except WebSocketDisconnect:
        logger.info("[Web] WebSocket client disconnected")
    except Exception:
        logger.exception("[Web] WebSocket error")
