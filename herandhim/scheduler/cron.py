"""
Cron-based LLM job scheduler for herandhim.

Two sources of jobs
-------------------
1. Static jobs   — defined in context/cron/jobs.yaml (human-configured)
2. Dynamic jobs  — added at runtime by the Agent via cron_add / cron_remove
                   tool calls; persisted to context/cron/dynamic_jobs.json

Session isolation
-----------------
Each job gets its own persistent session via the shared SessionManager:
    session_id = "cron:{job_id}"

This means:
  - Jobs don't share context with each other or with user conversations.
  - The same job accumulates history across multiple runs.
  - Sessions can be reset via SessionManager.reset("cron:{job_id}").

Agent cron tools
----------------
Expose these to the Agent via agent.py:
    cron_add(job_id, cron, prompt, deliver_to_chat_id=None)
    cron_remove(job_id)
    cron_list()

jobs.yaml format
----------------
jobs:
  - id: daily_summary
    cron: "0 9 * * *"
    prompt: "Summarise my tasks and memory for today."
    deliver_to: telegram
    chat_id: 123456789
    enabled: true
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import yaml
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

if TYPE_CHECKING:
    from ..channels.line_bot import LineBot
    from ..channels.telegram_bot import TelegramBot
    from ..session_manager import SessionManager

logger = logging.getLogger(__name__)

def _cron_dir() -> str:
    from .. import config as _cfg
    return os.path.join(str(_cfg.HERANDHIM_HOME), "context", "cron")


def _dynamic_jobs_file() -> str:
    return os.path.join(_cron_dir(), "dynamic_jobs.json")


def _default_jobs_path() -> str:
    return os.path.join(_cron_dir(), "jobs.yaml")


class CronScheduler:
    """
    Loads job definitions from YAML and schedules them with APScheduler.

    Each job runs inside its own session ("cron:{job_id}") managed by the
    shared SessionManager, keeping job context isolated and persistent.
    """

    def __init__(
        self,
        session_manager: "SessionManager",
        jobs_path: str | None = None,
        telegram_bot: "TelegramBot | None" = None,
        timezone: str | None = None,
        line_bot: "LineBot | None" = None,
    ) -> None:
        self._sm = session_manager
        self._jobs_path = jobs_path or _default_jobs_path()
        self._telegram_bot = telegram_bot
        self._line_bot = line_bot
        self._proactive_messenger: Any = None
        self._timezone = timezone or "UTC"
        self._scheduler = AsyncIOScheduler(timezone=self._timezone)
        self._dynamic_jobs_lock = threading.Lock()

    def set_telegram_bot(self, bot: "TelegramBot") -> None:
        """Late-bind the Telegram bot (used when bot is created after CronScheduler)."""
        self._telegram_bot = bot

    def set_line_bot(self, bot: "LineBot | None") -> None:
        """Late-bind the LINE bot (used when LINE starts alongside/after CronScheduler)."""
        self._line_bot = bot

    def set_proactive_messenger(self, messenger: Any) -> None:
        """Late-bind ProactiveMessenger for one-shot co-experience check-ins."""
        self._proactive_messenger = messenger

    def schedule_one_shot(
        self,
        job_id: str,
        run_at: datetime,
        callback: Any,
        *,
        kwargs: dict[str, Any] | None = None,
    ) -> bool:
        """Schedule a one-shot APScheduler DateTrigger job."""
        try:
            dt = run_at
            if dt.tzinfo is None:
                try:
                    from zoneinfo import ZoneInfo

                    from ..core import timectx
                    dt = dt.replace(tzinfo=ZoneInfo(timectx.bot_timezone()))
                except Exception:
                    pass
            self._scheduler.add_job(
                callback,
                trigger=DateTrigger(run_date=dt),
                id=job_id,
                kwargs=kwargs or {},
                replace_existing=True,
            )
            return True
        except Exception as exc:
            logger.debug("[CronScheduler] schedule_one_shot %s failed: %s", job_id, exc)
            return False

    def schedule_co_experience_checkin(
        self,
        session_id: str,
        run_at: datetime,
    ) -> bool:
        """Schedule a proactive gate tick right when a focus/co-experience timer finishes."""
        pm = self._proactive_messenger
        if pm is None or not session_id:
            return False
        if session_id.startswith("line:"):
            channel = "line"
            chat_id: int | str = session_id[len("line:"):]
        elif session_id.startswith("telegram:"):
            channel = "telegram"
            raw_id = session_id[len("telegram:"):]
            chat_id = int(raw_id) if raw_id.lstrip("-").isdigit() else raw_id
        else:
            return False
        safe_id = session_id.replace(":", "_")
        # Add +1s safety margin so sub-second timer jitter never fires before check_in_at
        return self.schedule_one_shot(
            f"co_exp_{safe_id}",
            run_at + timedelta(seconds=1),
            pm._tick,
            kwargs={"chat_id": chat_id, "channel": channel, "allow_any_channel": True},
        )

    # ── YAML loading ─────────────────────────────────────────────────────────

    def _load_jobs(self) -> list[dict]:
        if not os.path.exists(self._jobs_path):
            logger.info("[CronScheduler] No jobs file found at %s — skipping.", self._jobs_path)
            return []
        with open(self._jobs_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data.get("jobs", [])

    # ── Job execution ────────────────────────────────────────────────────────

    async def _run_job(
        self,
        job_id: str,
        prompt: str,
        deliver_to: str | None,
        chat_id: int | None,
    ) -> None:
        if deliver_to == "line" and chat_id and self._line_bot is not None:
            if not self._line_bot.quota.can_push(1):
                logger.info("[CronScheduler] LINE monthly push quota reached — skipping job '%s'.", job_id)
                return

        session_id = f"cron:{job_id}"
        logger.info("[CronScheduler] Running job '%s' (session='%s')", job_id, session_id)

        agent = self._sm.get_or_create(session_id)
        loop = asyncio.get_running_loop()
        try:
            async with self._sm.acquire(session_id):
                response = await asyncio.wait_for(
                    loop.run_in_executor(None, agent.chat, prompt),
                    timeout=300.0,
                )
            logger.info("[CronScheduler] Job '%s' completed.", job_id)
        except Exception as exc:
            logger.exception("[CronScheduler] Job '%s' failed: %s", job_id, exc)
            response = f"[Cron job '{job_id}' failed]\n{exc}"

        if deliver_to == "telegram" and chat_id and self._telegram_bot:
            try:
                header = f"📋 Cron job: {job_id}\n\n"
                await self._telegram_bot.send_message(chat_id, header + (response or ""))
            except Exception as exc:
                logger.error(
                    "[CronScheduler] Failed to deliver job '%s' to Telegram: %s", job_id, exc
                )
        elif deliver_to == "line" and chat_id and self._line_bot:
            try:
                header = f"📋 Cron job: {job_id}\n\n"
                await self._line_bot.send_message(str(chat_id), header + (response or ""))
            except Exception as exc:
                logger.error(
                    "[CronScheduler] Failed to deliver job '%s' to LINE: %s", job_id, exc
                )

    # ── Scheduler lifecycle ──────────────────────────────────────────────────

    def load_and_register_jobs(self) -> int:
        """Parse jobs.yaml and register enabled jobs with APScheduler. Returns count."""
        jobs = self._load_jobs()
        registered = 0
        for job in jobs:
            job_id = job.get("id", "unnamed")
            if not job.get("enabled", True):
                logger.info("[CronScheduler] Skipping disabled job '%s'", job_id)
                continue

            cron_expr = job.get("cron")
            prompt = job.get("prompt")
            if not cron_expr or not prompt:
                logger.warning(
                    "[CronScheduler] Job '%s' is missing 'cron' or 'prompt' — skipped.", job_id
                )
                continue

            deliver_to = job.get("deliver_to")
            chat_id = job.get("chat_id")

            trigger = _parse_cron(cron_expr)
            self._scheduler.add_job(
                self._run_job,
                trigger=trigger,
                id=job_id,
                kwargs={
                    "job_id": job_id,
                    "prompt": prompt,
                    "deliver_to": deliver_to,
                    "chat_id": chat_id,
                },
                replace_existing=True,
            )
            logger.info(
                "[CronScheduler] Registered job '%s' (session='cron:%s') cron='%s'",
                job_id, job_id, cron_expr,
            )
            registered += 1

        return registered

    def start(self) -> None:
        """Start the APScheduler background scheduler (static + dynamic jobs)."""
        static_count = self.load_and_register_jobs()
        dynamic_count = self._register_dynamic_jobs()
        total = static_count + dynamic_count
        if total == 0:
            logger.info("[CronScheduler] No jobs to schedule — scheduler will start but be idle.")
        self._scheduler.start()
        logger.info(
            "[CronScheduler] Scheduler started: %d static + %d dynamic job(s).",
            static_count, dynamic_count,
        )

    def stop(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("[CronScheduler] Scheduler stopped.")

    def reload_jobs(self) -> int:
        """Hot-reload static jobs from the YAML file without stopping the scheduler."""
        self._scheduler.remove_all_jobs()
        static_count = self.load_and_register_jobs()
        dynamic_count = self._register_dynamic_jobs()
        return static_count + dynamic_count

    # ── Dynamic job management (called by Agent cron tools) ──────────────────

    def _load_dynamic_jobs(self) -> dict[str, dict]:
        """Load persisted dynamic jobs from JSON. Returns {job_id: job_dict}."""
        djf = _dynamic_jobs_file()
        if not os.path.exists(djf):
            return {}
        try:
            with open(djf, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("[CronScheduler] Failed to load dynamic jobs: %s", exc)
            return {}

    def _save_dynamic_jobs(self, jobs: dict[str, dict]) -> None:
        """Save dynamic jobs to disk. Caller must hold _dynamic_jobs_lock."""
        from ..core.jsonl_utils import atomic_write_json
        atomic_write_json(_dynamic_jobs_file(), jobs, trailing_newline=False)

    def _register_dynamic_jobs(self) -> int:
        """Register all persisted dynamic jobs with the scheduler."""
        jobs = self._load_dynamic_jobs()
        registered = 0
        for job_id, job in jobs.items():
            # Skip if a static job with the same ID exists
            if self._scheduler.get_job(job_id):
                logger.warning(
                    "[CronScheduler] Skipping dynamic job '%s' — a static job with the same ID exists.",
                    job_id,
                )
                continue
            try:
                self._scheduler.add_job(
                    self._run_job,
                    trigger=_parse_cron(job["cron"]),
                    id=job_id,
                    kwargs={
                        "job_id": job_id,
                        "prompt": job["prompt"],
                        "deliver_to": job.get("deliver_to"),
                        "chat_id": job.get("chat_id"),
                    },
                    replace_existing=True,
                )
                registered += 1
                logger.info("[CronScheduler] Restored dynamic job '%s'", job_id)
            except Exception as exc:
                logger.error("[CronScheduler] Failed to restore dynamic job '%s': %s", job_id, exc)
        return registered

    # Per-user cap on dynamic jobs.  Keeps a single user from filling the
    # APScheduler thread pool with self-scheduled chats (which would also
    # burn the operator's shared LLM API key).
    _MAX_USER_CRON_JOBS = 5

    def add_dynamic_job(
        self,
        job_id: str,
        cron_expr: str,
        prompt: str,
        deliver_to: str | None = None,
        chat_id: int | None = None,
    ) -> str:
        """
        Add a new dynamic job (called from the Agent cron_add tool).
        Persists to dynamic_jobs.json so it survives restarts.
        Rejects when the per-user job count is already at the cap (unless
        the new job is *replacing* an existing one with the same id).
        """
        try:
            trigger = _parse_cron(cron_expr)
        except ValueError as exc:
            return f"Invalid cron expression: {exc}"

        from .. import config as _cfg
        cap = int(_cfg.get_int("quota", "maxCronJobs",
                               default=self._MAX_USER_CRON_JOBS)
                  or self._MAX_USER_CRON_JOBS)
        with self._dynamic_jobs_lock:
            existing = self._load_dynamic_jobs()
        if job_id not in existing and len(existing) >= cap:
            return (
                f"Refused: you already have {len(existing)} cron jobs (cap {cap}). "
                "Remove one with `cron_remove` before adding more."
            )

        self._scheduler.add_job(
            self._run_job,
            trigger=trigger,
            id=job_id,
            kwargs={
                "job_id": job_id,
                "prompt": prompt,
                "deliver_to": deliver_to,
                "chat_id": chat_id,
            },
            replace_existing=True,
        )

        with self._dynamic_jobs_lock:
            jobs = self._load_dynamic_jobs()
            jobs[job_id] = {
                "cron": cron_expr,
                "prompt": prompt,
                "deliver_to": deliver_to,
                "chat_id": chat_id,
            }
            self._save_dynamic_jobs(jobs)
        logger.info("[CronScheduler] Added dynamic job '%s' (cron='%s')", job_id, cron_expr)
        return f"Job '{job_id}' scheduled: runs '{cron_expr}'. Session: cron:{job_id}."

    def remove_dynamic_job(self, job_id: str) -> str:
        """Remove a dynamic job (called from the Agent cron_remove tool)."""
        with self._dynamic_jobs_lock:
            jobs = self._load_dynamic_jobs()
            if job_id not in jobs:
                if self._scheduler.get_job(job_id):
                    return f"Job '{job_id}' is a static job and cannot be removed via cron_remove."
                return f"Job '{job_id}' not found."
            try:
                self._scheduler.remove_job(job_id)
            except Exception:
                pass
            jobs.pop(job_id, None)
            self._save_dynamic_jobs(jobs)
        logger.info("[CronScheduler] Removed dynamic job '%s'", job_id)
        return f"Job '{job_id}' removed."

    def list_jobs(self) -> str:
        """Return a human-readable list of all active jobs (called from cron_list tool)."""
        scheduler_jobs = self._scheduler.get_jobs()
        dynamic = self._load_dynamic_jobs()
        if not scheduler_jobs:
            return "No scheduled jobs."
        lines = []
        for job in scheduler_jobs:
            tag = "[dynamic]" if job.id in dynamic else "[static]"
            next_run = job.next_run_time.strftime("%Y-%m-%d %H:%M %Z") if job.next_run_time else "paused"
            lines.append(f"  {tag} {job.id} | next: {next_run}")
        return "Active cron jobs:\n" + "\n".join(lines)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _parse_cron(expr: str) -> CronTrigger:
    """Convert a 5-field cron expression string into an APScheduler CronTrigger."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression (expected 5 fields): '{expr}'")
    minute, hour, day, month, day_of_week = parts
    return CronTrigger(
        minute=minute,
        hour=hour,
        day=day,
        month=month,
        day_of_week=day_of_week,
    )
