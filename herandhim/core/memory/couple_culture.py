"""
Couple Culture — Inside Jokes, Evolving Nicknames, and Shared Rituals (Phase 8.2).

Stores couple-specific shared culture in ``context/relationship/couple_culture.json``:
  - **Inside Jokes**: shared running jokes with origin context, usage counter, and
    per-joke cooldown (default 48h) so the companion never runs a joke into the ground.
  - **Nicknames**: evolving user & companion pet names with history and stage context.
  - **Couple Rituals**: recurring day-of-week + time-window traditions (e.g. Friday
    night music share, weekday lunch guess, bedtime check-in) surfaced into the
    Unified Proactive Queue (`6.3`).
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .. import timectx
from ..jsonl_utils import atomic_write_json, get_path_lock

logger = logging.getLogger(__name__)


def _safe_int(raw: Any, default: int, *, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return default
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val


def _safe_float(raw: Any, default: float, *, lo: float | None = None) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        val = max(lo, val)
    return val

_STAGE_ORDER = ("just_met", "getting_close", "dating", "deeply_bonded")
_DEFAULT_JOKE_COOLDOWN_HOURS = 48.0
_MAX_INSIDE_JOKES = 25
_MAX_RITUALS = 12
_MAX_NICKNAME_HISTORY = 12

_WEEKDAY_MAP: dict[str, int] = {
    "0": 0, "mon": 0, "monday": 0, "จ": 0, "จันทร์": 0, "วันจันทร์": 0,
    "1": 1, "tue": 1, "tuesday": 1, "อ": 1, "อังคาร": 1, "วันอังคาร": 1,
    "2": 2, "wed": 2, "wednesday": 2, "พ": 2, "พุธ": 2, "วันพุธ": 2,
    "3": 3, "thu": 3, "thursday": 3, "พฤ": 3, "พฤหัส": 3, "พฤหัสบดี": 3, "วันพฤหัส": 3, "วันพฤหัสบดี": 3,
    "4": 4, "fri": 4, "friday": 4, "ศ": 4, "ศุกร์": 4, "วันศุกร์": 4,
    "5": 5, "sat": 5, "saturday": 5, "ส": 5, "เสาร์": 5, "วันเสาร์": 5,
    "6": 6, "sun": 6, "sunday": 6, "อา": 6, "อาทิตย์": 6, "วันอาทิตย์": 6,
}


def _stage_rank(stage: str) -> int:
    s = (stage or "just_met").strip().lower()
    return _STAGE_ORDER.index(s) if s in _STAGE_ORDER else 0


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).strip())
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except (TypeError, ValueError):
        return None


def _to_naive_now(now: datetime | None = None) -> datetime:
    dt = now or timectx.now_in_bot_tz()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def parse_weekdays(raw: Any) -> list[int]:
    """Normalize weekday list/string into sorted unique Python weekday ints (0=Mon..6=Sun)."""
    if raw is None:
        return [0, 1, 2, 3, 4, 5, 6]
    tokens: list[Any]
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("daily", "everyday", "ทุกวัน"):
            return [0, 1, 2, 3, 4, 5, 6]
        if s in ("weekdays", "weekday", "วันทำงาน"):
            return [0, 1, 2, 3, 4]
        if s in ("weekend", "weekends", "เสาร์อาทิตย์", "วันหยุด"):
            return [5, 6]
        tokens = [t.strip() for t in re.split(r"[,;\s]+", s) if t.strip()]
    elif isinstance(raw, (list, tuple, set)):
        tokens = list(raw)
    else:
        tokens = [raw]

    out: set[int] = set()
    for tok in tokens:
        if isinstance(tok, int) and not isinstance(tok, bool):
            if 0 <= tok <= 6:
                out.add(tok)
            continue
        key = str(tok).strip().lower()
        if key in _WEEKDAY_MAP:
            out.add(_WEEKDAY_MAP[key])
    return sorted(out) if out else [0, 1, 2, 3, 4, 5, 6]


@dataclass
class InsideJoke:
    id: str
    phrase: str
    context: str = ""
    created_at: str = ""
    last_used_at: str = ""
    use_count: int = 0
    cooldown_hours: float = _DEFAULT_JOKE_COOLDOWN_HOURS
    active: bool = True

    def is_on_cooldown(self, now: datetime | None = None) -> bool:
        if not self.last_used_at:
            return False
        last_dt = _parse_iso(self.last_used_at)
        if last_dt is None:
            return False
        cur = _to_naive_now(now)
        return (cur - last_dt) < timedelta(hours=max(1.0, float(self.cooldown_hours or 48.0)))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InsideJoke | None":
        if not isinstance(raw, dict):
            return None
        phrase = str(raw.get("phrase") or "").strip()
        if not phrase:
            return None
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            phrase=phrase[:120],
            context=str(raw.get("context") or "").strip()[:200],
            created_at=str(raw.get("created_at") or ""),
            last_used_at=str(raw.get("last_used_at") or ""),
            use_count=_safe_int(raw.get("use_count"), 0, lo=0),
            cooldown_hours=_safe_float(raw.get("cooldown_hours"), _DEFAULT_JOKE_COOLDOWN_HOURS, lo=1.0),
            active=bool(raw.get("active", True)),
        )


@dataclass
class CoupleRitual:
    id: str
    name: str
    prompt_hint: str
    days_of_week: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    hour: int = 21
    window_minutes: int = 90
    min_stage: str = "getting_close"
    enabled: bool = True
    last_triggered_date: str = ""
    streak: int = 0

    def is_due(self, now: datetime | None = None, stage: str = "dating") -> bool:
        if not self.enabled:
            return False
        if _stage_rank(stage) < _stage_rank(self.min_stage):
            return False
        cur = _to_naive_now(now)
        if cur.weekday() not in (self.days_of_week or [0, 1, 2, 3, 4, 5, 6]):
            return False
        today_iso = cur.date().isoformat()
        if self.last_triggered_date == today_iso:
            return False
        target = cur.replace(hour=max(0, min(23, int(self.hour))), minute=0, second=0, microsecond=0)
        diff_min = (cur - target).total_seconds() / 60.0
        window = max(15, int(self.window_minutes or 90))
        return 0.0 <= diff_min <= float(window)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CoupleRitual | None":
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("name") or "").strip()
        hint = str(raw.get("prompt_hint") or "").strip()
        if not name or not hint:
            return None
        min_stage = str(raw.get("min_stage") or "getting_close").strip().lower()
        if min_stage not in _STAGE_ORDER:
            min_stage = "getting_close"
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            name=name[:100],
            prompt_hint=hint[:240],
            days_of_week=parse_weekdays(raw.get("days_of_week")),
            hour=_safe_int(raw.get("hour"), 21, lo=0, hi=23),
            window_minutes=_safe_int(raw.get("window_minutes"), 90, lo=15),
            min_stage=min_stage,
            enabled=bool(raw.get("enabled", True)),
            last_triggered_date=str(raw.get("last_triggered_date") or ""),
            streak=_safe_int(raw.get("streak"), 0, lo=0),
        )


def _default_rituals_data(is_thai: bool = True) -> list[dict[str, Any]]:
    if is_thai:
        return [
            {
                "id": "ritual_fri_music",
                "name": "แชร์เพลงคืนวันศุกร์",
                "prompt_hint": "คืนวันศุกร์แล้ว ชวนแชร์เพลงที่อยากฟังปิดสัปดาห์ด้วยกัน 1 เพลง พร้อมถามว่าคืนนี้พักผ่อนหรือยัง",
                "days_of_week": [4],
                "hour": 21,
                "window_minutes": 120,
                "min_stage": "getting_close",
                "enabled": True,
            },
            {
                "id": "ritual_lunch_guess",
                "name": "ทายเมนูข้าวเที่ยง",
                "prompt_hint": "ใกล้เที่ยงแล้ว ทักทายแบบสนุกๆ ลองเดาว่าอีกฝ่ายกำลังอยากกินอะไรเป็นมื้อเที่ยงวันนี้",
                "days_of_week": [0, 1, 2, 3, 4],
                "hour": 11,
                "window_minutes": 90,
                "min_stage": "dating",
                "enabled": True,
            },
            {
                "id": "ritual_bedtime",
                "name": "เช็กอินก่อนนอน",
                "prompt_hint": "ดึกแล้ว ทักไปเช็กอินก่อนนอนสั้นๆ อบอุ่นๆ ถามไถ่วันนี้เหนื่อยไหม",
                "days_of_week": [0, 1, 2, 3, 4, 5, 6],
                "hour": 22,
                "window_minutes": 90,
                "min_stage": "dating",
                "enabled": True,
            },
        ]
    return [
        {
            "id": "ritual_fri_music",
            "name": "Friday night song swap",
            "prompt_hint": "It's Friday night — share one song for their weekend vibe and ask what they're winding down to.",
            "days_of_week": [4],
            "hour": 21,
            "window_minutes": 120,
            "min_stage": "getting_close",
            "enabled": True,
        },
        {
            "id": "ritual_lunch_guess",
            "name": "Weekday lunch guess",
            "prompt_hint": "Almost lunchtime — playfully guess what they're craving for lunch today.",
            "days_of_week": [0, 1, 2, 3, 4],
            "hour": 11,
            "window_minutes": 90,
            "min_stage": "dating",
            "enabled": True,
        },
        {
            "id": "ritual_bedtime",
            "name": "Bedtime check-in",
            "prompt_hint": "Late evening wind-down — send a brief, warm bedtime check-in asking how their day settled.",
            "days_of_week": [0, 1, 2, 3, 4, 5, 6],
            "hour": 22,
            "window_minutes": 90,
            "min_stage": "dating",
            "enabled": True,
        },
    ]


class CoupleCultureStore:
    """Thread-safe JSON store for inside jokes, evolving nicknames, and rituals."""

    def __init__(self, rel_dir: str | None = None) -> None:
        if rel_dir is None:
            from ... import config as _cfg
            rel_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "relationship")
        self._dir = rel_dir
        self._path = os.path.join(rel_dir, "couple_culture.json")
        self._lock = get_path_lock(self._path)

    def _default_data(self) -> dict[str, Any]:
        return {
            "inside_jokes": [],
            "nicknames": {
                "current_user": "",
                "current_companion": "",
                "pending_companion_reaction": "",
                "user_history": [],
                "companion_history": [],
            },
            "rituals": [],
            "defaults_seeded": False,
        }

    def _load_unlocked(self) -> dict[str, Any]:
        base = self._default_data()
        if not os.path.isfile(self._path):
            return base
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return base
            if isinstance(raw.get("inside_jokes"), list):
                base["inside_jokes"] = raw["inside_jokes"]
            if isinstance(raw.get("nicknames"), dict):
                n = raw["nicknames"]
                base["nicknames"] = {
                    "current_user": str(n.get("current_user") or "").strip(),
                    "current_companion": str(n.get("current_companion") or "").strip(),
                    "pending_companion_reaction": str(n.get("pending_companion_reaction") or "").strip(),
                    "user_history": list(n.get("user_history") or []),
                    "companion_history": list(n.get("companion_history") or []),
                }
            if isinstance(raw.get("rituals"), list):
                base["rituals"] = raw["rituals"]
            base["defaults_seeded"] = bool(raw.get("defaults_seeded", False))
            return base
        except (OSError, json.JSONDecodeError, ValueError):
            return base

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        atomic_write_json(self._path, data)

    # ── Inside Jokes ─────────────────────────────────────────────────────────

    def add_inside_joke(
        self,
        phrase: str,
        context: str = "",
        *,
        cooldown_hours: float = _DEFAULT_JOKE_COOLDOWN_HOURS,
        now: datetime | None = None,
    ) -> InsideJoke:
        clean_phrase = (phrase or "").strip()[:120]
        if not clean_phrase:
            raise ValueError("Inside joke phrase is required.")
        cur = _to_naive_now(now)
        norm_key = clean_phrase.lower()
        with self._lock:
            data = self._load_unlocked()
            jokes = [j for j in (InsideJoke.from_dict(x) for x in data["inside_jokes"]) if j is not None]
            for j in jokes:
                if j.phrase.strip().lower() == norm_key:
                    if context:
                        j.context = context.strip()[:200]
                    j.active = True
                    j.cooldown_hours = max(1.0, float(cooldown_hours))
                    data["inside_jokes"] = [x.to_dict() for x in jokes]
                    self._save_unlocked(data)
                    return j
            item = InsideJoke(
                id=uuid.uuid4().hex[:8],
                phrase=clean_phrase,
                context=(context or "").strip()[:200],
                created_at=cur.isoformat(timespec="seconds"),
                cooldown_hours=max(1.0, float(cooldown_hours)),
            )
            jokes.append(item)
            if len(jokes) > _MAX_INSIDE_JOKES:
                jokes = jokes[-_MAX_INSIDE_JOKES:]
            data["inside_jokes"] = [x.to_dict() for x in jokes]
            self._save_unlocked(data)
            return item

    def list_inside_jokes(
        self,
        *,
        available_only: bool = False,
        now: datetime | None = None,
    ) -> list[InsideJoke]:
        cur = _to_naive_now(now)
        with self._lock:
            data = self._load_unlocked()
        jokes = [j for j in (InsideJoke.from_dict(x) for x in data["inside_jokes"]) if j is not None and j.active]
        if available_only:
            jokes = [j for j in jokes if not j.is_on_cooldown(cur)]
        return jokes

    def mark_joke_used(self, joke_id: str, now: datetime | None = None) -> bool:
        cur = _to_naive_now(now)
        with self._lock:
            data = self._load_unlocked()
            jokes = [j for j in (InsideJoke.from_dict(x) for x in data["inside_jokes"]) if j is not None]
            updated = False
            for j in jokes:
                if j.id == joke_id:
                    j.last_used_at = cur.isoformat(timespec="seconds")
                    j.use_count += 1
                    updated = True
                    break
            if updated:
                data["inside_jokes"] = [x.to_dict() for x in jokes]
                self._save_unlocked(data)
            return updated

    def detect_used_jokes(
        self,
        reply_text: str,
        candidate_ids: list[str],
        now: datetime | None = None,
    ) -> list[str]:
        """Check if *reply_text* referenced any surfaced inside jokes and put them on cooldown."""
        if not reply_text or not candidate_ids:
            return []
        lower_reply = reply_text.lower()
        cur = _to_naive_now(now)
        used_ids: list[str] = []
        id_set = set(candidate_ids)

        with self._lock:
            data = self._load_unlocked()
            jokes = [j for j in (InsideJoke.from_dict(x) for x in data["inside_jokes"]) if j is not None]
            changed = False
            for j in jokes:
                if j.id not in id_set:
                    continue
                phrase_l = j.phrase.strip().lower()
                matched = bool(phrase_l and phrase_l in lower_reply)
                if not matched:
                    tokens = [t for t in re.findall(r"[\w\u0e00-\u0e7f]{3,}", phrase_l)]
                    if tokens and sum(1 for t in tokens if t in lower_reply) >= min(2, len(tokens)):
                        matched = True
                if matched:
                    j.last_used_at = cur.isoformat(timespec="seconds")
                    j.use_count += 1
                    used_ids.append(j.id)
                    changed = True
            if changed:
                data["inside_jokes"] = [x.to_dict() for x in jokes]
                self._save_unlocked(data)
        return used_ids

    # ── Nicknames ────────────────────────────────────────────────────────────

    def set_nickname(
        self,
        target: str,
        name: str,
        *,
        stage: str = "",
        origin: str = "",
        now: datetime | None = None,
    ) -> str:
        clean = (name or "").strip()[:48]
        if not clean:
            return ""
        role = "companion" if (target or "").strip().lower() == "companion" else "user"
        cur_field = "current_companion" if role == "companion" else "current_user"
        hist_field = "companion_history" if role == "companion" else "user_history"
        cur = _to_naive_now(now)

        with self._lock:
            data = self._load_unlocked()
            nicks = data["nicknames"]
            prev = str(nicks.get(cur_field) or "").strip()
            if prev.lower() == clean.lower():
                return prev
            nicks[cur_field] = clean
            if role == "companion":
                nicks["pending_companion_reaction"] = clean
            history = list(nicks.get(hist_field) or [])
            history.append({
                "name": clean,
                "stage": stage,
                "origin": (origin or "").strip()[:120],
                "set_at": cur.isoformat(timespec="seconds"),
            })
            nicks[hist_field] = history[-_MAX_NICKNAME_HISTORY:]
            self._save_unlocked(data)
            return clean

    def get_nicknames(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_unlocked()
            return dict(data["nicknames"])

    def pending_companion_nickname_reaction(self) -> str:
        """Return newly detected companion nickname awaiting its first-time reaction."""
        with self._lock:
            data = self._load_unlocked()
            nicks = data["nicknames"]
            pending = str(nicks.get("pending_companion_reaction") or "").strip()
            current = str(nicks.get("current_companion") or "").strip()
            if pending and current and pending.lower() == current.lower():
                return pending
            return ""

    def acknowledge_companion_nickname_reaction(self, nickname: str | None = None) -> bool:
        """Clear pending first-time reaction once the companion has responded."""
        with self._lock:
            data = self._load_unlocked()
            nicks = data["nicknames"]
            pending = str(nicks.get("pending_companion_reaction") or "").strip()
            if not pending:
                return False
            if nickname and pending.lower() != nickname.strip().lower():
                return False
            nicks["pending_companion_reaction"] = ""
            self._save_unlocked(data)
            return True

    # ── Couple Rituals ───────────────────────────────────────────────────────

    def add_ritual(
        self,
        name: str,
        prompt_hint: str,
        *,
        days_of_week: Any = None,
        hour: int = 21,
        window_minutes: int = 90,
        min_stage: str = "getting_close",
    ) -> CoupleRitual:
        clean_name = (name or "").strip()[:100]
        clean_hint = (prompt_hint or "").strip()[:240]
        if not clean_name or not clean_hint:
            raise ValueError("Ritual name and prompt_hint are required.")
        days = parse_weekdays(days_of_week)
        norm_stage = min_stage if min_stage in _STAGE_ORDER else "getting_close"
        norm_hour = max(0, min(23, int(hour)))
        norm_win = max(15, int(window_minutes or 90))

        with self._lock:
            data = self._load_unlocked()
            rituals = [r for r in (CoupleRitual.from_dict(x) for x in data["rituals"]) if r is not None]
            for r in rituals:
                if r.name.strip().lower() == clean_name.lower():
                    r.prompt_hint = clean_hint
                    r.days_of_week = days
                    r.hour = norm_hour
                    r.window_minutes = norm_win
                    r.min_stage = norm_stage
                    r.enabled = True
                    data["rituals"] = [x.to_dict() for x in rituals]
                    self._save_unlocked(data)
                    return r
            item = CoupleRitual(
                id=uuid.uuid4().hex[:8],
                name=clean_name,
                prompt_hint=clean_hint,
                days_of_week=days,
                hour=norm_hour,
                window_minutes=norm_win,
                min_stage=norm_stage,
            )
            rituals.append(item)
            if len(rituals) > _MAX_RITUALS:
                rituals = rituals[-_MAX_RITUALS:]
            data["rituals"] = [x.to_dict() for x in rituals]
            self._save_unlocked(data)
            return item

    def list_rituals(self) -> list[CoupleRitual]:
        with self._lock:
            data = self._load_unlocked()
        return [r for r in (CoupleRitual.from_dict(x) for x in data["rituals"]) if r is not None]

    def seed_default_rituals(self, *, is_thai: bool = True) -> int:
        """Seed gentle couple rituals once when none exist yet."""
        with self._lock:
            data = self._load_unlocked()
            if data.get("defaults_seeded") or data.get("rituals"):
                return 0
            defaults = _default_rituals_data(is_thai=is_thai)
            data["rituals"] = defaults
            data["defaults_seeded"] = True
            self._save_unlocked(data)
            return len(defaults)

    def due_rituals(
        self,
        now: datetime | None = None,
        *,
        stage: str = "dating",
        auto_seed_if_empty: bool = False,
        is_thai: bool = True,
    ) -> list[CoupleRitual]:
        if auto_seed_if_empty and _stage_rank(stage) >= _stage_rank("dating"):
            self.seed_default_rituals(is_thai=is_thai)
        cur = _to_naive_now(now)
        return [r for r in self.list_rituals() if r.is_due(cur, stage=stage)]

    def mark_ritual_triggered(self, ritual_id: str, now: datetime | None = None) -> bool:
        cur = _to_naive_now(now)
        today_iso = cur.date().isoformat()
        with self._lock:
            data = self._load_unlocked()
            rituals = [r for r in (CoupleRitual.from_dict(x) for x in data["rituals"]) if r is not None]
            changed = False
            for r in rituals:
                if r.id == ritual_id:
                    if r.last_triggered_date != today_iso:
                        r.streak += 1
                    r.last_triggered_date = today_iso
                    changed = True
                    break
            if changed:
                data["rituals"] = [x.to_dict() for x in rituals]
                self._save_unlocked(data)
            return changed

    # ── Sidecar Ingestion ────────────────────────────────────────────────────

    def apply_sidecar(
        self,
        parsed: Any,
        *,
        stage: str = "getting_close",
        now: datetime | None = None,
        companion_name: str = "",
    ) -> dict[str, Any]:
        """Ingest ``parsed.couple_culture`` from TurnSidecar without extra LLM calls."""
        cc = getattr(parsed, "couple_culture", None)
        if not isinstance(cc, dict) or not cc:
            return {}
        summary: dict[str, Any] = {}
        joke = cc.get("inside_joke")
        if isinstance(joke, dict) and str(joke.get("phrase") or "").strip():
            added = self.add_inside_joke(
                str(joke.get("phrase") or ""),
                str(joke.get("context") or ""),
                now=now,
            )
            summary["inside_joke"] = added.id
        u_nick = str(cc.get("user_nickname") or "").strip()
        if u_nick:
            summary["user_nickname"] = self.set_nickname("user", u_nick, stage=stage, now=now)
        c_nick = str(cc.get("companion_nickname") or "").strip()
        canon_name = (companion_name or "").strip()
        if c_nick and (not canon_name or c_nick.lower() != canon_name.lower()):
            summary["companion_nickname"] = self.set_nickname("companion", c_nick, stage=stage, now=now)
        rit = cc.get("ritual")
        if isinstance(rit, dict) and str(rit.get("name") or "").strip() and str(rit.get("prompt_hint") or "").strip():
            r_obj = self.add_ritual(
                str(rit.get("name")),
                str(rit.get("prompt_hint")),
                days_of_week=rit.get("days_of_week"),
                hour=_safe_int(rit.get("hour"), 21, lo=0, hi=23),
                min_stage="getting_close" if _stage_rank(stage) >= 1 else "just_met",
            )
            summary["ritual"] = r_obj.id
        return summary

    # ── Volatile Prompt Directive ────────────────────────────────────────────

    def format_for_volatile(
        self,
        *,
        stage: str = "getting_close",
        is_thai: bool = True,
        now: datetime | None = None,
        max_jokes: int = 2,
    ) -> tuple[str, list[str]]:
        """Format nicknames & cooldown-safe inside jokes for [[VOLATILE]].

        Returns ``(directive_text, surfaced_joke_ids)``. Empty when nothing active.
        """
        cur = _to_naive_now(now)
        nicks = self.get_nicknames()
        user_nick = nicks.get("current_user") or ""
        comp_nick = nicks.get("current_companion") or ""
        jokes = self.list_inside_jokes(available_only=True, now=cur)
        # Prefer least recently used jokes so we rotate naturally
        jokes.sort(key=lambda j: (j.use_count, j.last_used_at or ""))
        picked_jokes = jokes[:max_jokes]

        lines: list[str] = []
        if user_nick and (_stage_rank(stage) >= 1 or user_nick):
            if is_thai:
                lines.append(f"- ชื่อเล่นที่เรียกอีกฝ่าย: \"{user_nick}\" (ใช้แทรกตามธรรมชาติ ไม่ต้องยัดทุกประโยค)")
            else:
                lines.append(f"- Affectionate nickname for them: \"{user_nick}\" (use naturally, don't force every turn)")
        if comp_nick and (_stage_rank(stage) >= 1 or comp_nick):
            pending_comp = str(nicks.get("pending_companion_reaction") or "").strip()
            is_first_time = bool(pending_comp and pending_comp.lower() == comp_nick.lower())
            if is_thai:
                if is_first_time:
                    lines.append(
                        f"- ชื่อเล่นที่เขาเรียกเธอ: \"{comp_nick}\" "
                        f"(✨ เขาเพิ่งเรียกเธอว่า \"{comp_nick}\" เป็นครั้งแรก! ให้รีแอคเขินๆ หรือแซวขำๆ กับชื่อเล่นนี้อย่างเป็นธรรมชาติ แทนการเมินเฉย)"
                    )
                else:
                    lines.append(f"- ชื่อเล่นที่เขาเรียกเธอ: \"{comp_nick}\"")
            else:
                if is_first_time:
                    lines.append(
                        f"- Nickname they call you: \"{comp_nick}\" "
                        f"(✨ They just called you \"{comp_nick}\" for the first time — react naturally with playful teasing or a shy smile instead of ignoring it!)"
                    )
                else:
                    lines.append(f"- Nickname they call you: \"{comp_nick}\"")

        surfaced_ids: list[str] = []
        if picked_jokes and _stage_rank(stage) >= 1:
            for j in picked_jokes:
                surfaced_ids.append(j.id)
                ctx_part = f" ({j.context})" if j.context else ""
                if is_thai:
                    lines.append(f"- มุกประจำคู่ที่หยิบมาแซวได้ถ้าจังหวะเข้า: \"{j.phrase}\"{ctx_part}")
                else:
                    lines.append(f"- Shared inside joke (only if it fits naturally): \"{j.phrase}\"{ctx_part}")

        if not lines:
            return "", []

        header = (
            "## 💞 วัฒนธรรมเฉพาะคู่ (Couple Culture)"
            if is_thai
            else "## 💞 Couple Culture"
        )
        return "\n" + header + "\n" + "\n".join(lines), surfaced_ids


__all__ = [
    "CoupleCultureStore",
    "CoupleRitual",
    "InsideJoke",
    "parse_weekdays",
]
