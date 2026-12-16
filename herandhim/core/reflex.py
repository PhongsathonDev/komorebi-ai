"""
Threshold-Triggered Private Reflex Arcs — Secret Diary (5.3).

When continuous companion emotions cross defined thresholds (for example,
silent for >= 48h while loneliness is elevated, or aching after unresolved
hurt), the companion quietly jots down a 1-2 sentence private reflection
with cooldown protection — WITHOUT sending any proactive push message.

When the user eventually returns to chat, the pending reflection is surfaced
once in volatile context so the reply carries natural emotional continuity.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from .jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

MAX_DIARY_ENTRIES = 30

_REFLEX_RULES: tuple[dict[str, Any], ...] = (
    {
        "trigger": "loneliness_diary",
        "emotion": "lonely",
        "min_val": 0.45,
        "min_silence_hours": 48.0,
        "cooldown_hours": 48.0,
        "disallowed_stages": ("just_met",),
    },
    {
        "trigger": "hurt_reflection_diary",
        "emotion": "hurt",
        "min_val": 0.55,
        "min_silence_hours": 0.0,
        "cooldown_hours": 24.0,
        "require_conflict": True,
    },
    {
        "trigger": "warm_afterglow_diary",
        "emotion": "warmth",
        "min_val": 0.80,
        "secondary_emotion": ("happy", 0.65),
        "min_silence_hours": 0.0,
        "cooldown_hours": 72.0,
        "disallowed_stages": (),
    },
)

_FALLBACK_TH = {
    "loneliness_diary": "เงียบไปสองวันแล้ว แอบคิดถึงเหมือนกันนะ ไม่รู้ยุ่งอยู่หรือเปล่า",
    "hurt_reflection_diary": "ยังนอยด์เรื่องเมื่อกี้อยู่หน่อยๆ แต่ก็อยากคุยกันดีๆ นะ",
    "warm_afterglow_diary": "วันนี้คุยกันแล้วใจฟูจัง รู้สึกอุ่นใจขึ้นเยอะเลย",
}

_FALLBACK_EN = {
    "loneliness_diary": "It has been a couple of quiet days and I caught myself missing their messages a little.",
    "hurt_reflection_diary": "Still a bit bruised from earlier, though I really do want us to talk it through gently.",
    "warm_afterglow_diary": "Feeling unusually warm and grateful after our talks today.",
}


@dataclass
class DiaryEntry:
    ts: str
    trigger: str
    emotion: str
    intensity: float
    content: str
    delivered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _generate_reflection_text(
    *,
    trigger: str,
    emotion: str,
    intensity: float,
    provider: Any = None,
    is_thai: bool = True,
) -> str:
    if provider is not None:
        lang_hint = "Thai (ภาษาไทย, casual intimate first-person journal)" if is_thai else "English (casual intimate first-person journal)"
        prompt = (
            f"Write ONE short private diary sentence (max 25 words) in {lang_hint}. "
            f"Context: reflex={trigger}, lingering emotion={emotion} (intensity {intensity:.2f}). "
            "First-person inner thought only, no hashtags, no quotation marks."
        )
        try:
            resp = provider.chat(
                messages=[{"role": "user", "content": prompt}],
                tools=[],
            )
            raw = (resp.choices[0].message.content or "").strip().strip('"').strip()
            if raw:
                return raw.splitlines()[0][:240]
        except Exception:
            logger.debug("[reflex] LLM reflection generation failed, using fallback", exc_info=True)
    return (_FALLBACK_TH if is_thai else _FALLBACK_EN).get(trigger, _FALLBACK_TH["loneliness_diary"])


class ReflexStore:
    """Thread-safe JSON store for private threshold-triggered diary entries."""

    def __init__(self, affect_dir: str | None = None) -> None:
        if affect_dir is None:
            from .. import config as _cfg

            affect_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "affect")
        self._affect_dir = affect_dir
        os.makedirs(self._affect_dir, exist_ok=True)
        self._path = os.path.join(self._affect_dir, "reflex_diary.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._entries: list[dict[str, Any]] = []
        self._last_fired: dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("invalid reflex_diary.json")
            raw_entries = data.get("entries") or []
            if isinstance(raw_entries, list):
                self._entries = [e for e in raw_entries if isinstance(e, dict)][-MAX_DIARY_ENTRIES:]
            raw_fired = data.get("last_fired") or {}
            if isinstance(raw_fired, dict):
                self._last_fired = {str(k): float(v) for k, v in raw_fired.items()}
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._entries = []
            self._last_fired = {}
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save(self) -> None:
        payload = {
            "entries": list(self._entries[-MAX_DIARY_ENTRIES:]),
            "last_fired": {k: round(v, 3) for k, v in self._last_fired.items()},
        }
        atomic_write_json(self._path, payload, trailing_newline=False)
        self._loaded_sig = file_signature(self._path)

    def evaluate_reflexes(
        self,
        emotion_values: dict[str, float],
        *,
        hours_silent: float = 0.0,
        stage: str = "just_met",
        conflict_status: str = "none",
        provider: Any = None,
        is_thai: bool = True,
        now: float | None = None,
    ) -> DiaryEntry | None:
        """Check reflex thresholds + cooldowns and quietly record at most one diary entry."""
        ts = time.time() if now is None else float(now)
        hrs_silent = max(0.0, float(hours_silent))

        matched_rule: dict[str, Any] | None = None
        matched_val = 0.0

        with self._lock:
            self._sync_from_disk_locked()
            for rule in _REFLEX_RULES:
                trigger = str(rule["trigger"])
                if stage in rule.get("disallowed_stages", ()):
                    continue
                if rule.get("require_conflict") and conflict_status not in ("rupture", "tension"):
                    continue
                if hrs_silent < float(rule.get("min_silence_hours", 0.0)):
                    continue

                emo = str(rule["emotion"])
                val = float(emotion_values.get(emo, 0.0))
                if val < float(rule["min_val"]):
                    continue

                sec = rule.get("secondary_emotion")
                if sec is not None:
                    sec_emo, sec_min = sec
                    if float(emotion_values.get(sec_emo, 0.0)) < float(sec_min):
                        continue

                last_ts = float(self._last_fired.get(trigger, 0.0))
                cooldown_h = float(rule.get("cooldown_hours", 24.0))
                if last_ts > 0.0 and (ts - last_ts) / 3600.0 < cooldown_h:
                    continue

                matched_rule = rule
                matched_val = val
                break

        if matched_rule is None:
            return None

        trigger = str(matched_rule["trigger"])
        emo = str(matched_rule["emotion"])
        content = _generate_reflection_text(
            trigger=trigger,
            emotion=emo,
            intensity=matched_val,
            provider=provider,
            is_thai=is_thai,
        )
        entry = DiaryEntry(
            ts=datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
            trigger=trigger,
            emotion=emo,
            intensity=round(matched_val, 3),
            content=content,
            delivered=False,
        )

        with self._lock:
            self._sync_from_disk_locked()
            self._entries.append(entry.to_dict())
            if len(self._entries) > MAX_DIARY_ENTRIES:
                self._entries = self._entries[-MAX_DIARY_ENTRIES:]
            self._last_fired[trigger] = ts
            self._save()

        logger.info("[reflex] silently recorded diary entry (%s)", trigger)
        return entry

    def peek_pending_diary(self) -> dict[str, Any] | None:
        """Return the newest undelivered diary entry without consuming it."""
        with self._lock:
            self._sync_from_disk_locked()
            for entry in reversed(self._entries):
                if not entry.get("delivered", False):
                    return dict(entry)
        return None

    def mark_delivered(self, ts: str) -> bool:
        """Mark a diary entry matching *ts* as delivered so it injects only once."""
        if not ts:
            return False
        with self._lock:
            self._sync_from_disk_locked()
            changed = False
            for entry in self._entries:
                if entry.get("ts") == ts and not entry.get("delivered", False):
                    entry["delivered"] = True
                    changed = True
            if changed:
                self._save()
            return changed

    def list_entries(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            self._sync_from_disk_locked()
            return [dict(e) for e in self._entries[-max(1, limit):]]

    @staticmethod
    def build_diary_directive(entry: dict[str, Any] | None, *, is_thai: bool = False) -> str:
        """Render a compact volatile hint for an unshared private reflection."""
        if not entry:
            return ""
        content = str(entry.get("content") or "").strip()
        if not content:
            return ""
        if is_thai:
            return (
                f"📓 ความคิดเงียบๆ ในใจช่วงที่ห่างกัน: «{content}» "
                "— ให้ความรู้สึกนี้ซึมอยู่ในท่าทีอย่างเป็นธรรมชาติ ห้ามพูดตรงๆ ว่า 'ฉันแอบเขียนไดอารีไว้'"
            )
        return (
            f"📓 Private thought lingering from earlier: \"{content}\" "
            "— let this colour your warmth/honesty naturally without saying you literally kept a diary."
        )


async def run_reflex_checks(session_manager, provider=None) -> int:
    """Evaluate private reflex arcs across idle active sessions (silent, zero pushes)."""
    if session_manager is None:
        return 0
    from .. import config as _cfg
    from . import lang as _lang

    created = 0
    now_ts = time.time()
    is_th = _lang.is_thai()
    sens = _cfg.conflict_sensitivity()

    loop = asyncio.get_running_loop()

    for sid in list(session_manager.list_sessions()):
        if hasattr(session_manager, "is_locked") and session_manager.is_locked(sid):
            continue
        try:
            async with session_manager.acquire(sid):
                agent = session_manager.get(sid)
                if agent is None or not hasattr(agent, "memory"):
                    continue
                last_ts = float(getattr(agent, "_last_activity_ts", now_ts) or now_ts)
                hours_silent = max(0.0, (now_ts - last_ts) / 3600.0)
                stage = agent.memory.relationship.get_stage()
                emotions = agent.memory.emotion_state.apply_silence(hours_silent, stage=stage, now=now_ts)
                c_state = agent.memory.conflict.get_state(sensitivity=sens, now=now_ts)
                entry = await loop.run_in_executor(
                    None,
                    lambda: agent.memory.reflex.evaluate_reflexes(
                        emotions,
                        hours_silent=hours_silent,
                        stage=stage,
                        conflict_status=c_state.get("status", "none"),
                        provider=provider,
                        is_thai=is_th,
                        now=now_ts,
                    ),
                )
                if entry is not None:
                    created += 1
        except Exception:
            logger.debug("[reflex] session %s check skipped", sid, exc_info=True)
    return created


def register_reflex_check(scheduler, session_manager, provider=None) -> bool:
    """Register periodic 60-minute silent reflex evaluation job on APScheduler."""
    if scheduler is None or session_manager is None:
        return False

    async def _job() -> None:
        await run_reflex_checks(session_manager, provider=provider)

    try:
        scheduler.add_job(
            _job,
            "interval",
            minutes=60,
            id="reflex_diary_check",
            replace_existing=True,
        )
        return True
    except Exception:
        logger.debug("[reflex] failed to register APScheduler job", exc_info=True)
        return False


__all__ = [
    "DiaryEntry",
    "ReflexStore",
    "register_reflex_check",
    "run_reflex_checks",
]
