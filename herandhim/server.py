"""
Daemon server for HerAndHim — Telegram channel.

Starts the Telegram bot alongside the web dashboard.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time as _time

from . import config
from .core.llm.base import LLMProvider
from .core.persistent_agent import PersistentAgent
from .core.session_store import SessionStore
from .scheduler.cron import CronScheduler
from .scheduler.heartbeat import create_heartbeat
from .scheduler.planner import generate_daily_plan, plan_is_stale, register_daily_planner
from .scheduler.proactive import (
    ProactiveMessenger,
    get_proactive_chat_id,
    get_proactive_line_user_id,
)
from .session_manager import SessionManager

logger = logging.getLogger(__name__)


def _detect_local_timezone() -> str:
    """Detect the local IANA timezone for cron scheduling.

    Check order:
    1. TZ environment variable
    2. /etc/localtime symlink (Linux/macOS)
    3. time.timezone offset → Etc/GMT±N
    """
    # 1. Explicit TZ env var
    tz = os.environ.get("TZ")
    if tz:
        return tz

    # 2. /etc/localtime symlink (Linux/macOS)
    try:
        if os.path.islink("/etc/localtime"):
            link = os.readlink("/etc/localtime")
            # Usually: /usr/share/zoneinfo/Asia/Shanghai
            parts = link.split("/")
            # Take the last two parts (region/city)
            if len(parts) >= 2:
                candidate = "/".join(parts[-2:])
                if candidate not in ("zoneinfo",):
                    return candidate
    except Exception:
        pass

    # 3. Fallback: offset-based Etc/GMT
    # time.timezone is seconds west of UTC (negative for east)
    offset_hours = -_time.timezone // 3600
    if offset_hours == 0:
        return "UTC"
    return f"Etc/GMT{'-' if offset_hours > 0 else '+'}{abs(offset_hours)}"


# Module-level handles so the dashboard can reach the global APScheduler when
# hot-adding a freshly-onboarded user or new channel without restarting the daemon.
_global_scheduler = None
_cron_scheduler: CronScheduler | None = None
_session_manager: SessionManager | None = None
_proactive_messenger: ProactiveMessenger | None = None
_selfie_scheduler = None
_active_provider = None
_heartbeat_started = False


def get_global_scheduler():
    return _global_scheduler


def _ensure_runtime(provider: LLMProvider):
    """Lazily initialize the shared session manager, scheduler, RAG, planner,
    proactive messenger, and selfie scheduler once per daemon lifetime."""
    global _global_scheduler, _cron_scheduler, _session_manager
    global _proactive_messenger, _selfie_scheduler, _active_provider

    _active_provider = provider
    if (
        _session_manager is not None
        and _cron_scheduler is not None
        and _proactive_messenger is not None
        and _selfie_scheduler is not None
    ):
        return _session_manager, _cron_scheduler, _proactive_messenger, _selfie_scheduler

    store = SessionStore()
    session_manager = SessionManager(agent_factory=lambda sid: None, store=store)

    _tz = _detect_local_timezone()
    logger.info("[HerAndHim] Using timezone: %s", _tz)

    scheduler = CronScheduler(
        session_manager=session_manager,
        timezone=_tz,
    )

    _shared_rag = None
    _knowledge_path = os.path.join(str(config.HERANDHIM_HOME), "context", "knowledge")
    if os.path.exists(_knowledge_path):
        try:
            from .core.knowledge.rag import KnowledgeRAG
            _shared_rag = KnowledgeRAG(
                knowledge_dir=_knowledge_path,
                provider=provider,
                use_reranker=True,
            )
            logger.info("[HerAndHim] Shared KnowledgeRAG created (%d chunks)", len(_shared_rag))
        except Exception as exc:
            logger.warning("[HerAndHim] Failed to create shared KnowledgeRAG: %s", exc)

    def agent_factory(session_id: str) -> PersistentAgent:
        return PersistentAgent(
            provider=provider,
            store=store,
            session_id=session_id,
            cron_manager=scheduler,
            rag=_shared_rag,
            verbose=False,
        )

    session_manager.set_factory(agent_factory)

    register_daily_planner(scheduler._scheduler, provider)

    try:
        from .scheduler.overnight import register_overnight_consolidation
        register_overnight_consolidation(scheduler._scheduler, provider, session_manager)
    except Exception as exc:
        logger.warning("[HerAndHim] Overnight consolidation setup failed: %s", exc)

    if plan_is_stale():
        logger.info("[HerAndHim] Plan is stale or missing — generating now.")
        asyncio.create_task(generate_daily_plan(provider))

    scheduler.start()

    proactive = ProactiveMessenger(session_manager=session_manager)

    from .scheduler.selfie_task import SelfieScheduler
    selfie_sched = SelfieScheduler(scheduler=scheduler._scheduler)
    registered = selfie_sched.register()
    if registered:
        logger.info("[HerAndHim] Selfie scheduler registered (%d slot(s))", registered)

    _session_manager = session_manager
    _cron_scheduler = scheduler
    _global_scheduler = scheduler._scheduler
    _proactive_messenger = proactive
    _selfie_scheduler = selfie_sched
    return session_manager, scheduler, proactive, selfie_sched


async def start_telegram(
    provider: LLMProvider,
    fastapi_app=None,
) -> list:
    """Start the Telegram bot and supporting schedulers (backward-compatible wrapper)."""
    return await start_channels(provider, ["telegram"], fastapi_app=fastapi_app)


async def start_channels(
    provider: LLMProvider,
    channels: list[str],
    fastapi_app=None,
) -> list:
    """Start the requested messaging channels (Telegram and/or LINE) against the
    shared runtime (scheduler, proactive messenger, daily selfies, heartbeat)."""
    global _heartbeat_started

    if os.environ.get("HERANDHIM_BOTS_DISABLED", "").strip() in ("1", "true", "yes"):
        logger.info("[HerAndHim] HERANDHIM_BOTS_DISABLED — skipping channel startup")
        return []

    if provider is None:
        logger.warning("[HerAndHim] Provider not ready — skipping channel startup")
        return []

    session_manager, scheduler, proactive, selfie_sched = _ensure_runtime(provider)
    started_bots: list = []
    proactive_enabled = config.get_bool("proactive", "enabled", default=True)

    if "telegram" in channels:
        tg_bot = None
        try:
            from .channels.telegram_bot import create_bot_from_env
            tg_bot = create_bot_from_env(session_manager)
            scheduler.set_telegram_bot(tg_bot)
            proactive.set_telegram_bot(tg_bot)
            selfie_sched.set_telegram_bot(tg_bot)
            await tg_bot.start_async()
            started_bots.append(tg_bot)
            logger.info("[HerAndHim] Telegram bot started.")
        except Exception as exc:
            logger.warning("[HerAndHim] Telegram bot failed to start: %s", exc)

        if tg_bot is not None:
            try:
                proactive_chat_id = get_proactive_chat_id()
                if proactive_enabled and proactive_chat_id:
                    proactive.register(scheduler._scheduler, proactive_chat_id, channel="telegram")
                elif proactive_enabled:
                    def _on_tg_chat_learned(cid: int) -> None:
                        proactive.register(scheduler._scheduler, cid, channel="telegram")
                    tg_bot._on_chat_id_learned = _on_tg_chat_learned
                    logger.warning(
                        "[HerAndHim] Proactive messaging enabled for Telegram but no chat_id yet; "
                        "will auto-register on first inbound message."
                    )
            except Exception as exc:
                logger.warning("[HerAndHim] Telegram proactive messaging setup failed: %s", exc)

            if not _heartbeat_started:
                try:
                    hb = create_heartbeat(provider, telegram_bot=tg_bot)
                    await hb.start()
                    _heartbeat_started = True
                except Exception as exc:
                    logger.warning("[HerAndHim] Heartbeat monitor failed to start: %s", exc)

    if "line" in channels:
        line_bot = None
        try:
            from .channels.line_bot import create_line_bot
            line_bot = create_line_bot(session_manager)
            scheduler.set_line_bot(line_bot)
            proactive.set_line_bot(line_bot)
            selfie_sched.set_line_bot(line_bot)
            await line_bot.start_async()
            if fastapi_app is not None:
                fastapi_app.state.line_bot = line_bot
            started_bots.append(line_bot)
            logger.info("[HerAndHim] LINE channel started.")
        except Exception as exc:
            logger.warning("[HerAndHim] LINE channel failed to start: %s", exc)

        if line_bot is not None:
            try:
                line_uid = get_proactive_line_user_id()
                if proactive_enabled and line_uid:
                    proactive.register(scheduler._scheduler, line_uid, channel="line")
                elif proactive_enabled:
                    def _on_line_uid_learned(uid: str) -> None:
                        proactive.register(scheduler._scheduler, uid, channel="line")
                    line_bot._on_user_id_learned = _on_line_uid_learned
                    logger.info(
                        "[HerAndHim] Proactive messaging enabled for LINE; waiting for first inbound "
                        "message to capture userId."
                    )
            except Exception as exc:
                logger.warning("[HerAndHim] LINE proactive messaging setup failed: %s", exc)

    return started_bots
