"""
SelfieScheduler — fires N selfies per day at configured times.

Configuration (herandhim.json):

    "selfie": {
        "enabled": true,
        "schedule": ["10:00", "16:00", "20:00"],   // local-time cron points
        "chatId": 123456789,                       // Telegram chat to deliver to
        "model": null,                             // override Seedream model
        "maxDaily": 3                              // safety cap
    }
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import config
from ..core import proactive_state as _pstate
from ..core import timectx
from ..core.image_gen import take_selfie
from ..core.image_gen.selfie import is_enabled

if TYPE_CHECKING:
    from ..channels.line_bot import LineBot
    from ..channels.telegram_bot import TelegramBot

logger = logging.getLogger(__name__)


DEFAULT_SCHEDULE = ["10:00", "16:00", "20:00"]


class SelfieScheduler:
    """Schedules and dispatches automatic selfies through APScheduler."""

    def __init__(
        self,
        telegram_bot: "TelegramBot | None" = None,
        scheduler: AsyncIOScheduler | None = None,
        line_bot: "LineBot | None" = None,
    ) -> None:
        self._tg = telegram_bot
        self._line = line_bot
        self._scheduler = scheduler or AsyncIOScheduler(timezone=timectx.bot_timezone())
        self._owned_scheduler = scheduler is None
        self._sent_today = 0
        self._last_date: str | None = None

    # ── Schedule wiring ─────────────────────────────────────────────────

    def _read_schedule(self) -> list[str]:
        raw = config.get_list("selfie", "schedule") or DEFAULT_SCHEDULE
        cleaned: list[str] = []
        for t in raw:
            if isinstance(t, str) and ":" in t:
                hh, _, mm = t.partition(":")
                if hh.isdigit() and mm.isdigit():
                    h_val, m_val = int(hh), int(mm)
                    if 0 <= h_val <= 23 and 0 <= m_val <= 59:
                        cleaned.append(f"{h_val:02d}:{m_val:02d}")
        return cleaned or DEFAULT_SCHEDULE

    def unregister(self) -> int:
        """Remove all scheduled selfie jobs. Returns number of jobs removed."""
        removed = 0
        for job in list(self._scheduler.get_jobs()):
            if getattr(job, "id", "").startswith("selfie_"):
                self._scheduler.remove_job(job.id)
                removed += 1
        return removed

    def register(self) -> int:
        self.unregister()
        if not is_enabled():
            logger.info("[SelfieScheduler] disabled (no Seedream key or selfie.enabled=false)")
            return 0

        tz_arg = None
        try:
            from zoneinfo import ZoneInfo
            tz_arg = ZoneInfo(timectx.bot_timezone())
        except Exception:
            tz_arg = None

        times = self._read_schedule()
        for slot in times:
            hh, mm = slot.split(":")
            self._scheduler.add_job(
                self._fire,
                trigger=CronTrigger(hour=int(hh), minute=int(mm), timezone=tz_arg),
                id=f"selfie_{slot}",
                replace_existing=True,
            )
        logger.info("[SelfieScheduler] registered %d slot(s): %s", len(times), times)
        return len(times)

    def set_telegram_bot(self, tg: "TelegramBot | None") -> None:
        self._tg = tg

    def set_line_bot(self, line_bot: "LineBot | None") -> None:
        self._line = line_bot

    def start(self) -> None:
        if self._owned_scheduler and not self._scheduler.running:
            self._scheduler.start()

    def stop(self) -> None:
        if self._owned_scheduler and self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    # ── Firing ──────────────────────────────────────────────────────────

    def _daily_cap_reached(self, now: datetime | None = None) -> bool:
        cur = now or timectx.now_in_bot_tz()
        today = cur.strftime("%Y-%m-%d")
        if self._last_date != today:
            self._last_date = today
            self._sent_today = 0
        cap = config.get_int("selfie", "maxDaily", default=len(DEFAULT_SCHEDULE))
        return self._sent_today >= cap

    async def _fire(self, now: datetime | None = None) -> None:
        if not config.get_bool("selfie", "enabled", default=True):
            return
        user_now, bot_now = timectx.resolve_user_and_bot_now(now)
        if self._daily_cap_reached(now=bot_now):
            logger.info("[SelfieScheduler] daily cap reached, skipping")
            return

        from .proactive import (
            ProactiveCandidate,
            evaluate_hard_gates,
            get_proactive_chat_id,
            get_proactive_line_user_id,
        )

        tg_chat_id = 0
        if self._tg is not None and config.proactive_channel_allowed("telegram"):
            tg_chat_id = config.get_int("selfie", "chatId") or get_proactive_chat_id() or 0

        line_user_id: str | None = None
        if self._line is not None and config.proactive_channel_allowed("line") and self._line.quota.can_push(1):
            line_user_id = (
                config.get_str("selfie", "lineUserId", default="").strip()
                or get_proactive_line_user_id()
            )

        if not tg_chat_id and not line_user_id:
            logger.warning("[SelfieScheduler] no deliverable Telegram or LINE target, skipping")
            return

        # Enforce Unified Proactive Hard Gates per deliverable channel
        avail = "free"
        try:
            from ..core import life_sim as _life_sim
            avail = str(_life_sim.get_current_activity(bot_now).get("availability") or "free")
        except Exception:
            avail = "free"

        quiet_range = (
            config.get_int("proactive", "quietStart", default=0),
            config.get_int("proactive", "quietEnd", default=8),
        )
        max_daily = config.get_int("proactive", "maxDaily", default=6)
        presence = _pstate.get_presence_store()

        def _gate_ok(session_id: str) -> bool:
            focus_quiet = False
            try:
                from ..core.co_experience import CoExperienceStore
                focus_quiet = CoExperienceStore().is_quiet_focus_active(session_id, now=bot_now)
            except Exception:
                focus_quiet = False
            cand = ProactiveCandidate(
                id=f"selfie:{bot_now.strftime('%H:%M')}",
                source="scheduled_selfie",
                topic="scheduled selfie",
                prompt_hint="daily selfie",
                priority=45,
                allow_when_busy=False,
            )
            ok, reason = evaluate_hard_gates(
                cand,
                session_id=session_id,
                now=user_now,
                quiet_range=quiet_range,
                max_daily=max_daily,
                companion_availability=avail,
                can_deliver=True,
                enabled=True,
                presence=presence,
                focus_quiet_active=focus_quiet,
            )
            if not ok:
                logger.debug("[SelfieScheduler] Hard gate blocked %s (%s)", session_id, reason)
            return ok

        tg_sid = f"telegram:{tg_chat_id}" if tg_chat_id else ""
        line_sid = f"line:{line_user_id}" if line_user_id else ""
        if tg_chat_id and not _gate_ok(tg_sid):
            tg_chat_id = 0
        if line_user_id and not _gate_ok(line_sid):
            line_user_id = None

        if not tg_chat_id and not line_user_id:
            return

        model = config.get_str("selfie", "model", default="") or None

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                None,
                lambda: take_selfie(model=model, now=bot_now),
            )
        except Exception as exc:
            logger.exception("[SelfieScheduler] generation failed: %s", exc)
            return

        sent_any = False
        if self._tg is not None and tg_chat_id:
            try:
                await self._tg.send_photo(tg_chat_id, result.path, caption=result.caption())
                sent_any = True
                _pstate.record_sent(tg_sid, now=user_now)
                logger.info(
                    "[SelfieScheduler] sent selfie #%d to Telegram chat %d (%s)",
                    self._sent_today + 1, tg_chat_id, result.path,
                )
            except Exception as exc:
                logger.error("[SelfieScheduler] Telegram send failed: %s", exc)

        if self._line is not None and line_user_id:
            try:
                cap = result.caption() or ""
                ok = await self._line.send_photo(line_user_id, result.path, caption=cap)
                if ok:
                    sent_any = True
                    _pstate.record_sent(line_sid, now=user_now)
                    logger.info(
                        "[SelfieScheduler] sent selfie #%d to LINE user %s (%s)",
                        self._sent_today + 1, line_user_id, result.path,
                    )
            except Exception as exc:
                logger.error("[SelfieScheduler] LINE send failed: %s", exc)

        if sent_any:
            self._sent_today += 1
