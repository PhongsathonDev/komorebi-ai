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
    1. Configured ``persona.timezone`` / ``BOT_TIMEZONE`` (if valid ZoneInfo)
    2. ``TZ`` environment variable
    3. ``/etc/localtime`` symlink (Linux/macOS)
    4. ``time.timezone`` offset -> ``Etc/GMT±N``
    """
    try:
        from zoneinfo import ZoneInfo
        cfg_tz = config.get_str("persona", "timezone", default="") or os.environ.get("BOT_TIMEZONE") or ""
        if cfg_tz:
            ZoneInfo(cfg_tz)
            return cfg_tz
    except Exception:
        pass

    # 2. Explicit TZ env var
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
_shared_rag = None
_heartbeat_started = False


def get_global_scheduler():
    return _global_scheduler


def _make_agent_factory(provider: LLMProvider, store: SessionStore, scheduler: CronScheduler, shared_rag):
    def agent_factory(session_id: str) -> PersistentAgent:
        return PersistentAgent(
            provider=provider,
            store=store,
            session_id=session_id,
            cron_manager=scheduler,
            rag=shared_rag,
            verbose=bool(config.get("agent", "verbose", default=False)),
        )
    return agent_factory


def _ensure_runtime(provider: LLMProvider):
    """Lazily initialize the shared session manager, scheduler, RAG, planner,
    proactive messenger, and selfie scheduler once per daemon lifetime."""
    global _global_scheduler, _cron_scheduler, _session_manager
    global _proactive_messenger, _selfie_scheduler, _active_provider, _shared_rag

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

    session_manager.set_factory(_make_agent_factory(provider, store, scheduler, _shared_rag))

    register_daily_planner(scheduler._scheduler, provider)

    try:
        from .scheduler.overnight import register_overnight_consolidation
        register_overnight_consolidation(scheduler._scheduler, provider, session_manager)
    except Exception as exc:
        logger.warning("[HerAndHim] Overnight consolidation setup failed: %s", exc)

    try:
        from .core.compaction import register_idle_compaction
        register_idle_compaction(scheduler._scheduler, session_manager)
    except Exception as exc:
        logger.warning("[HerAndHim] Idle compaction setup failed: %s", exc)

    try:
        from .core.reflex import register_reflex_check
        register_reflex_check(scheduler._scheduler, session_manager, provider)
    except Exception as exc:
        logger.warning("[HerAndHim] Reflex diary check setup failed: %s", exc)

    if plan_is_stale():
        logger.info("[HerAndHim] Plan is stale or missing — generating now.")
        try:
            asyncio.get_running_loop()
            asyncio.create_task(generate_daily_plan(provider))
        except RuntimeError:
            pass

    scheduler.start()

    proactive = ProactiveMessenger(session_manager=session_manager)
    scheduler.set_proactive_messenger(proactive)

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


def invalidate_sessions() -> int:
    """Drop in-memory SessionManager agents (preserving Markdown files on disk)."""
    if _session_manager is None:
        return 0
    sids = list(_session_manager.list_sessions())
    for sid in sids:
        _session_manager.remove(sid)
    return len(sids)


def reload_sessions_identity(*, reload_memory_index: bool = False) -> int:
    """Refresh soul/persona/tools (and optional memory index) on active SessionManager agents."""
    if _session_manager is None:
        return 0
    from .core.agent import _load_text_dir_or_file

    home = config.HERANDHIM_HOME
    soul = _load_text_dir_or_file(str(home / "context" / "soul"), label="Soul")
    persona = _load_text_dir_or_file(str(home / "context" / "persona"), label="Persona")
    tools_notes = _load_text_dir_or_file(str(home / "context" / "tools"), label="Tools")
    count = 0
    for sid in list(_session_manager.list_sessions()):
        agent = _session_manager.get(sid)
        if agent is None:
            continue
        agent.soul_instruction = soul
        agent.persona_instruction = persona
        agent.tools_notes = tools_notes
        agent._needs_onboarding = False
        if reload_memory_index and hasattr(agent, "memory") and hasattr(agent.memory, "storage"):
            agent.memory.storage._load()
        agent._init_system_prompt()
        count += 1
    return count


def reload_runtime_settings(
    provider: LLMProvider | None = None,
    *,
    reset_sessions: bool = False,
) -> dict:
    """Re-apply live config changes to in-memory session manager and schedulers."""
    global _active_provider

    if provider is not None:
        _active_provider = provider
        if _session_manager is not None and _cron_scheduler is not None:
            _session_manager.set_factory(
                _make_agent_factory(provider, _session_manager._store or SessionStore(), _cron_scheduler, _shared_rag)
            )
    if provider is not None or reset_sessions:
        invalidate_sessions()

    proactive_enabled = config.get_bool("proactive", "enabled", default=True)
    selfie_slots = 0
    overnight_active = False

    if _global_scheduler is not None:
        effective_provider = provider or _active_provider
        if effective_provider is not None:
            try:
                register_daily_planner(_global_scheduler, effective_provider)
            except Exception as exc:
                logger.warning("[HerAndHim] Daily planner reload failed: %s", exc)

        if _session_manager is not None:
            try:
                from .core.compaction import register_idle_compaction
                register_idle_compaction(_global_scheduler, _session_manager)
            except Exception as exc:
                logger.warning("[HerAndHim] Idle compaction reload failed: %s", exc)
            try:
                from .core.reflex import register_reflex_check
                register_reflex_check(_global_scheduler, _session_manager, effective_provider)
            except Exception as exc:
                logger.warning("[HerAndHim] Reflex check reload failed: %s", exc)

        if _proactive_messenger is not None:
            tg_bot = getattr(_proactive_messenger, "_telegram_bot", None)
            if tg_bot is not None:
                if proactive_enabled and config.proactive_channel_allowed("telegram"):
                    cid = get_proactive_chat_id()
                    if cid:
                        _proactive_messenger.register(_global_scheduler, cid, channel="telegram")
                        tg_bot._on_chat_id_learned = None
                    else:
                        _proactive_messenger.unregister(_global_scheduler, channel="telegram")

                        def _on_tg_learned(learned_cid: int) -> None:
                            if config.get_bool("proactive", "enabled", default=True) and config.proactive_channel_allowed("telegram"):
                                _proactive_messenger.register(_global_scheduler, learned_cid, channel="telegram")

                        tg_bot._on_chat_id_learned = _on_tg_learned
                else:
                    _proactive_messenger.unregister(_global_scheduler, channel="telegram")
                    tg_bot._on_chat_id_learned = None

            line_bot = getattr(_proactive_messenger, "_line_bot", None)
            if line_bot is not None:
                if proactive_enabled and config.proactive_channel_allowed("line"):
                    uid = get_proactive_line_user_id()
                    if uid:
                        _proactive_messenger.register(_global_scheduler, uid, channel="line")
                        line_bot._on_user_id_learned = None
                    else:
                        _proactive_messenger.unregister(_global_scheduler, channel="line")

                        def _on_line_learned(learned_uid: str) -> None:
                            if config.get_bool("proactive", "enabled", default=True) and config.proactive_channel_allowed("line"):
                                _proactive_messenger.register(_global_scheduler, learned_uid, channel="line")

                        line_bot._on_user_id_learned = _on_line_learned
                else:
                    _proactive_messenger.unregister(_global_scheduler, channel="line")
                    line_bot._on_user_id_learned = None

        if _selfie_scheduler is not None:
            selfie_slots = _selfie_scheduler.register()

        try:
            from .scheduler.overnight import register_overnight_consolidation
            overnight_active = register_overnight_consolidation(
                _global_scheduler, provider or _active_provider, _session_manager
            )
        except Exception as exc:
            logger.warning("[HerAndHim] Overnight consolidation reload failed: %s", exc)

    return {
        "schedulerRunning": bool(_global_scheduler is not None),
        "proactiveEnabled": proactive_enabled,
        "proactivePrimaryChannel": config.proactive_primary_channel(),
        "selfieSlots": selfie_slots,
        "overnightEnabled": overnight_active,
    }


def get_runtime_settings_status() -> dict:
    """Return live status of proactive messaging, selfie scheduler, and overnight jobs."""
    sched = _global_scheduler
    proactive_enabled = config.get_bool("proactive", "enabled", default=True)
    primary_channel = config.proactive_primary_channel()
    tg_chat_id = get_proactive_chat_id()
    line_user_id = get_proactive_line_user_id()

    tg_connected = bool(
        _proactive_messenger is not None
        and getattr(_proactive_messenger, "_telegram_bot", None) is not None
    )
    line_connected = bool(
        _proactive_messenger is not None
        and getattr(_proactive_messenger, "_line_bot", None) is not None
    )
    tg_job_active = bool(sched is not None and sched.get_job("proactive_tick") is not None)
    line_job_active = bool(sched is not None and sched.get_job("proactive_tick_line") is not None)
    today_counts = {}
    if _proactive_messenger is not None:
        try:
            today_counts = _proactive_messenger.status().get("todayCounts", {})
        except Exception:
            today_counts = {}

    try:
        from .core.image_gen.selfie import is_enabled as selfie_is_enabled
        selfie_enabled = selfie_is_enabled()
    except Exception:
        selfie_enabled = config.get_bool("selfie", "enabled", default=True)

    has_image_key = bool(config.get_str("skills", "seedream", "apiKey", env="ARK_API_KEY"))
    active_slots: list[str] = []
    if sched is not None:
        active_slots = sorted(
            job.id[len("selfie_"):]
            for job in sched.get_jobs()
            if getattr(job, "id", "").startswith("selfie_")
        )

    overnight_enabled = config.get_bool(
        "memory", "overnightConsolidation",
        env="HERANDHIM_MEMORY_OVERNIGHT_CONSOLIDATION", default=False,
    )
    overnight_job_active = bool(
        sched is not None and sched.get_job("overnight_memory_consolidation") is not None
    )

    return {
        "schedulerRunning": bool(sched is not None),
        "proactive": {
            "enabled": proactive_enabled,
            "primaryChannel": primary_channel,
            "telegramConnected": tg_connected,
            "lineConnected": line_connected,
            "telegramJobActive": tg_job_active,
            "lineJobActive": line_job_active,
            "telegramChatId": tg_chat_id,
            "lineUserId": line_user_id,
            "todayCounts": today_counts,
        },
        "selfie": {
            "enabled": selfie_enabled,
            "hasImageKey": has_image_key,
            "activeSlots": active_slots,
        },
        "overnight": {
            "enabled": overnight_enabled,
            "jobActive": overnight_job_active,
        },
    }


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
                if proactive_enabled and config.proactive_channel_allowed("telegram"):
                    proactive_chat_id = get_proactive_chat_id()
                    if proactive_chat_id:
                        proactive.register(scheduler._scheduler, proactive_chat_id, channel="telegram")
                        tg_bot._on_chat_id_learned = None
                    else:
                        def _on_tg_chat_learned(cid: int) -> None:
                            if config.get_bool("proactive", "enabled", default=True) and config.proactive_channel_allowed("telegram"):
                                proactive.register(scheduler._scheduler, cid, channel="telegram")
                        tg_bot._on_chat_id_learned = _on_tg_chat_learned
                        logger.warning(
                            "[HerAndHim] Proactive messaging enabled for Telegram but no chat_id yet; "
                            "will auto-register on first inbound message."
                        )
                else:
                    proactive.unregister(scheduler._scheduler, channel="telegram")
                    tg_bot._on_chat_id_learned = None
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
                if proactive_enabled and config.proactive_channel_allowed("line"):
                    line_uid = get_proactive_line_user_id()
                    if line_uid:
                        proactive.register(scheduler._scheduler, line_uid, channel="line")
                        line_bot._on_user_id_learned = None
                    else:
                        def _on_line_uid_learned(uid: str) -> None:
                            if config.get_bool("proactive", "enabled", default=True) and config.proactive_channel_allowed("line"):
                                proactive.register(scheduler._scheduler, uid, channel="line")
                        line_bot._on_user_id_learned = _on_line_uid_learned
                        logger.info(
                            "[HerAndHim] Proactive messaging enabled for LINE; waiting for first inbound "
                            "message to capture userId."
                        )
                else:
                    proactive.unregister(scheduler._scheduler, channel="line")
                    line_bot._on_user_id_learned = None
            except Exception as exc:
                logger.warning("[HerAndHim] LINE proactive messaging setup failed: %s", exc)

    return started_bots
