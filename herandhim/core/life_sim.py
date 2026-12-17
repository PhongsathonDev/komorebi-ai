"""Structured 24-hour life simulation, live activity status, Busy Mode, and delayed callbacks.

Produces and reads ``context/calendar/today_plan.json`` alongside the
human-readable ``context/calendar/today_plan.md`` so every subsystem (chat
volatile context, selfie scene builder, web status badge, proactive hard gates)
can query the companion's real-time activity, location, and availability.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import config
from . import timectx
from .jsonl_utils import atomic_replace

logger = logging.getLogger(__name__)

AVAILABILITY_STATES: tuple[str, ...] = (
    "free",
    "light_busy",
    "busy",
    "commuting",
    "sleeping",
)

AVAILABILITY_DELAY_RANGES: dict[str, tuple[float, float]] = {
    "free": (0.0, 2.0),
    "light_busy": (1.5, 4.0),
    "busy": (3.0, 8.0),
    "commuting": (2.5, 7.0),
    "sleeping": (4.0, 10.0),
}

_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
_MD_SLOT_RE = re.compile(r"^\s*[-*]?\s*(\d{1,2}):(\d{2})\s+(.+?)\s*$")
_STUDENT_OCC_HEADING_RE = re.compile(
    r"(?:^|\n)##\s*(?:อาชีพ|Occupation|职业|身份)\s*\n+([^\n#]+)",
    re.IGNORECASE,
)
_STUDENT_OCC_TEXT_RE = re.compile(
    r"(?:\bstudent\b|นักเรียน|นักศึกษา|นิสิต|ใน\s*มหาลัย|ในระดับมหาวิทยาลัย|在读|大学生|研究生)",
    re.IGNORECASE,
)
_MAX_TODAY_STATE_CLAIMS = 8
_CALLBACK_LOCK = threading.Lock()
_PLAN_LOCK = threading.RLock()
_STATE_LEDGER_LOCK = threading.RLock()


@dataclass
class ScheduleSlot:
    """Single chronological block in the companion's 24h schedule."""

    start: str
    end: str
    activity: str
    location: str = ""
    availability: str = "free"
    delay_min_sec: float = 0.0
    delay_max_sec: float = 2.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "activity": self.activity,
            "location": self.location,
            "availability": self.availability,
            "delay_min_sec": self.delay_min_sec,
            "delay_max_sec": self.delay_max_sec,
            "detail": self.detail,
        }


@dataclass
class StructuredDailyPlan:
    """Structured 24h schedule persisted to ``today_plan.json``."""

    date: str
    mood: str = ""
    weather: str = ""
    holiday: str = ""
    relationship_stage: str = ""
    slots: list[ScheduleSlot] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "mood": self.mood,
            "weather": self.weather,
            "holiday": self.holiday,
            "relationship_stage": self.relationship_stage,
            "slots": [s.to_dict() for s in self.slots],
        }


@dataclass
class PendingCallback:
    """Deferred follow-up message queued when the user texted during Busy Mode."""

    id: str
    session_id: str
    channel: str
    target_id: str
    topic_summary: str
    created_at: str
    due_after: str
    delivered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "channel": self.channel,
            "target_id": self.target_id,
            "topic_summary": self.topic_summary,
            "created_at": self.created_at,
            "due_after": self.due_after,
            "delivered": self.delivered,
        }


def _calendar_dir(base_dir: str | Path | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    return config.HERANDHIM_HOME / "context" / "calendar"


def plan_json_path(base_dir: str | Path | None = None) -> Path:
    return _calendar_dir(base_dir) / "today_plan.json"


def plan_md_path(base_dir: str | Path | None = None) -> Path:
    return _calendar_dir(base_dir) / "today_plan.md"


def callbacks_path(base_dir: str | Path | None = None) -> Path:
    return _calendar_dir(base_dir) / "delayed_callbacks.json"


def state_ledger_path(base_dir: str | Path | None = None) -> Path:
    return _calendar_dir(base_dir) / "today_state_claims.json"


def _is_thai_configured() -> bool:
    lang = (
        config.get_str("agent", "language", default="")
        or config.get_str("companion", "userLanguage", default="")
        or ""
    ).strip().lower()
    return lang.startswith("th")


def resolve_companion_occupation(persona_text: str = "") -> str:
    """Resolve the companion's occupation from config or ``persona.md``."""
    occ = (config.get_str("companion", "companionOccupation", default="") or "").strip().lower()
    if occ and occ != "other":
        return occ

    text = (persona_text or "").strip()
    if not text:
        persona_dir = config.HERANDHIM_HOME / "context" / "persona"
        candidates = [persona_dir / "persona.md"]
        if persona_dir.is_dir():
            candidates.extend(sorted(p for p in persona_dir.glob("*.md") if p.name != "persona.md"))
        for path in candidates:
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8")
                    if text.strip():
                        break
                except OSError:
                    continue

    if text:
        m = _STUDENT_OCC_HEADING_RE.search(text)
        if m and _STUDENT_OCC_TEXT_RE.search(m.group(1)):
            return "student"
        if _STUDENT_OCC_TEXT_RE.search(text):
            return "student"

    return occ


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        atomic_replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _normalize_hhmm(raw: str, default: str = "08:00") -> str:
    m = _TIME_RE.search(str(raw or ""))
    if not m:
        return default
    hh = max(0, min(23, int(m.group(1))))
    mm = max(0, min(59, int(m.group(2))))
    return f"{hh:02d}:{mm:02d}"


def _hhmm_to_minutes(hhmm: str) -> int:
    hh_s, _, mm_s = _normalize_hhmm(hhmm, "00:00").partition(":")
    return int(hh_s) * 60 + int(mm_s)


def _minutes_to_hhmm(minutes: int) -> str:
    m = minutes % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def normalize_availability(raw: str | None, activity: str = "") -> str:
    """Normalize an availability tag or infer it from activity text."""
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if val in AVAILABILITY_STATES:
        return val
    aliases = {
        "available": "free",
        "idle": "free",
        "relaxed": "free",
        "light": "light_busy",
        "moderate": "light_busy",
        "working": "busy",
        "meeting": "busy",
        "focus": "busy",
        "transit": "commuting",
        "commute": "commuting",
        "travel": "commuting",
        "sleep": "sleeping",
        "asleep": "sleeping",
        "bedtime": "sleeping",
    }
    if val in aliases:
        return aliases[val]
    return infer_availability_from_text(activity)


def infer_availability_from_text(activity: str) -> str:
    """Heuristic availability inference for legacy markdown plans."""
    t = (activity or "").lower()
    if any(k in t for k in (
        "นอน", "หลับ", "เข้านอน", "sleep", "asleep", "bedtime", "睡",
    )):
        return "sleeping"
    if any(k in t for k in (
        "เดินทาง", "รถไฟฟ้า", "bts", "mrt", "ขับรถ", "ขึ้นรถ", "นั่งรถ",
        "commut", "transit", "bus", "train", "subway", "通勤", "地铁", "公交",
    )):
        return "commuting"
    if any(k in t for k in (
        "ประชุม", "ปั่นงาน", "ติดพัน", "เข้าห้องเรียน", "สอบ", "ทำงานจริงจัง",
        "meeting", "deep work", "focus", "deadline", "class", "exam", "开会", "赶稿",
    )):
        return "busy"
    if any(k in t for k in (
        "ทำงาน", "วาดรูป", "เตรียม", "อ่านหนังสือ", "ทำกับข้าว", "ซักผ้า", "ช้อปปิ้ง",
        "work", "paint", "cook", "errand", "grocer", "画画", "做饭", "工作",
    )):
        return "light_busy"
    return "free"


def _make_slot(
    start: str,
    end: str,
    activity: str,
    *,
    location: str = "",
    availability: str | None = None,
    detail: str = "",
) -> ScheduleSlot:
    norm_start = _normalize_hhmm(start, "08:00")
    norm_end = _normalize_hhmm(end, _minutes_to_hhmm(_hhmm_to_minutes(norm_start) + 45))
    act_text = str(activity or "").strip()[:240]
    loc_text = str(location or "").strip()[:120]
    avail = normalize_availability(availability, act_text)
    dmin, dmax = AVAILABILITY_DELAY_RANGES[avail]
    return ScheduleSlot(
        start=norm_start,
        end=norm_end,
        activity=act_text,
        location=loc_text,
        availability=avail,
        delay_min_sec=dmin,
        delay_max_sec=dmax,
        detail=str(detail or "").strip()[:240],
    )


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _parse_markdown_slots(raw: str) -> list[ScheduleSlot]:
    parsed: list[tuple[str, str]] = []
    for line in (raw or "").splitlines():
        m = _MD_SLOT_RE.match(line)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            continue
        act = m.group(3).strip()
        if act:
            parsed.append((f"{hh:02d}:{mm:02d}", act))
    slots: list[ScheduleSlot] = []
    for idx, (start, act) in enumerate(parsed):
        if idx + 1 < len(parsed):
            end = parsed[idx + 1][0]
        else:
            end = _minutes_to_hhmm(_hhmm_to_minutes(start) + 45)
        slots.append(_make_slot(start, end, act))
    return slots


def parse_llm_plan_output(
    raw: str,
    *,
    date_str: str = "",
    mood: str = "",
    weather: str = "",
    holiday: str = "",
    relationship_stage: str = "",
) -> StructuredDailyPlan:
    """Parse LLM schedule output (JSON preferred, markdown fallback) into a StructuredDailyPlan."""
    date_val = date_str or timectx.now_in_bot_tz().date().isoformat()
    cleaned = _strip_json_fences(raw)

    data: Any = None
    for candidate in (cleaned,):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
            break
        except (json.JSONDecodeError, ValueError):
            start_obj = candidate.find("{")
            end_obj = candidate.rfind("}")
            start_arr = candidate.find("[")
            end_arr = candidate.rfind("]")
            snippet = ""
            if start_obj >= 0 and end_obj > start_obj and (start_arr < 0 or start_obj < start_arr):
                snippet = candidate[start_obj : end_obj + 1]
            elif start_arr >= 0 and end_arr > start_arr:
                snippet = candidate[start_arr : end_arr + 1]
            if snippet:
                try:
                    data = json.loads(snippet)
                except (json.JSONDecodeError, ValueError):
                    data = None

    raw_slots: list[Any] = []
    if isinstance(data, dict):
        mood = str(data.get("mood") or mood or "").strip()
        raw_slots = data.get("slots") if isinstance(data.get("slots"), list) else []
    elif isinstance(data, list):
        raw_slots = data

    slots: list[ScheduleSlot] = []
    for idx, item in enumerate(raw_slots):
        if not isinstance(item, dict):
            continue
        start = _normalize_hhmm(str(item.get("start") or item.get("time") or ""), "")
        act = str(item.get("activity") or item.get("desc") or "").strip()
        if not start or not act:
            continue
        raw_end = str(item.get("end") or "").strip()
        if not raw_end and idx + 1 < len(raw_slots) and isinstance(raw_slots[idx + 1], dict):
            raw_end = str(raw_slots[idx + 1].get("start") or raw_slots[idx + 1].get("time") or "")
        if not raw_end:
            raw_end = _minutes_to_hhmm(_hhmm_to_minutes(start) + 45)
        slots.append(
            _make_slot(
                start,
                raw_end,
                act,
                location=str(item.get("location") or ""),
                availability=item.get("availability"),
                detail=str(item.get("detail") or ""),
            )
        )

    if not slots:
        slots = _parse_markdown_slots(raw)

    return StructuredDailyPlan(
        date=date_val,
        mood=mood,
        weather=weather,
        holiday=holiday,
        relationship_stage=relationship_stage,
        slots=slots,
    )


def render_plan_markdown(plan: StructuredDailyPlan, *, lang: str = "en") -> str:
    """Render a StructuredDailyPlan as ``today_plan.md`` for prompt and scene compatibility."""
    ll = (lang or "en").lower()
    if ll.startswith("zh"):
        title = f"# {plan.date} 日程"
        mood_label = "精神状态"
    elif ll.startswith("th"):
        title = f"# ตารางชีวิตวันนี้ ({plan.date})"
        mood_label = "อารมณ์วันนี้"
    else:
        title = f"# Daily Schedule — {plan.date}"
        mood_label = "Mood"

    lines = [title, ""]
    if plan.holiday:
        lines.append(f"> {plan.holiday}")
    if plan.weather:
        for wline in str(plan.weather).splitlines():
            if wline.strip():
                lines.append(f"> {wline.strip()}")
    if plan.mood:
        lines.append(f"> {mood_label}: {plan.mood}" if ll == "en" else f"> {mood_label}：{plan.mood}")
    lines.append("")

    for slot in plan.slots:
        loc_suffix = f" @ {slot.location}" if slot.location else ""
        avail_tag = f" [{slot.availability}]" if slot.availability else ""
        detail_suffix = f" — {slot.detail}" if slot.detail else ""
        lines.append(f"- {slot.start} {slot.activity}{loc_suffix}{detail_suffix}{avail_tag}")

    return "\n".join(lines).rstrip() + "\n"


def save_structured_plan(
    plan: StructuredDailyPlan,
    *,
    lang: str = "en",
    base_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    """Persist ``today_plan.json`` and rendered ``today_plan.md`` atomically."""
    jp = plan_json_path(base_dir)
    mp = plan_md_path(base_dir)
    with _PLAN_LOCK:
        _atomic_write_text(jp, json.dumps(plan.to_dict(), indent=2, ensure_ascii=False) + "\n")
        _atomic_write_text(mp, render_plan_markdown(plan, lang=lang))
    return jp, mp


def _plan_valid_for_now(plan: StructuredDailyPlan, cur: datetime) -> bool:
    """Validate that *plan* is current for *cur* (allowing overnight wrap before 07:00)."""
    if not plan.slots:
        return False
    if not plan.date:
        return True
    try:
        plan_date = date.fromisoformat(plan.date)
    except ValueError:
        return True
    cur_date = cur.date()
    if plan_date == cur_date:
        return True
    if plan_date == (cur_date - timedelta(days=1)) and cur.hour < 7:
        linear = _linearize_slots(plan.slots)
        return bool(linear and linear[-1][1] >= 1440)
    return False


def load_structured_plan(
    now: datetime | None = None,
    *,
    base_dir: str | Path | None = None,
) -> StructuredDailyPlan | None:
    """Load today's structured plan, falling back to ``today_plan.md`` if JSON is missing."""
    cur = now or timectx.now_in_bot_tz()
    jp = plan_json_path(base_dir)
    with _PLAN_LOCK:
        if jp.is_file():
            try:
                raw = json.loads(jp.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    slots: list[ScheduleSlot] = []
                    for item in raw.get("slots") or []:
                        if not isinstance(item, dict):
                            continue
                        act = str(item.get("activity") or "").strip()
                        start = str(item.get("start") or "").strip()
                        if not act or not start:
                            continue
                        slots.append(
                            _make_slot(
                                start,
                                str(item.get("end") or ""),
                                act,
                                location=str(item.get("location") or ""),
                                availability=item.get("availability"),
                                detail=str(item.get("detail") or ""),
                            )
                        )
                    if slots:
                        plan = StructuredDailyPlan(
                            date=str(raw.get("date") or ""),
                            mood=str(raw.get("mood") or ""),
                            weather=str(raw.get("weather") or ""),
                            holiday=str(raw.get("holiday") or ""),
                            relationship_stage=str(raw.get("relationship_stage") or ""),
                            slots=slots,
                        )
                        return plan if _plan_valid_for_now(plan, cur) else None
            except (OSError, json.JSONDecodeError, ValueError):
                logger.debug("[life_sim] failed to parse today_plan.json", exc_info=True)

        mp = plan_md_path(base_dir)
        if mp.is_file():
            try:
                text = mp.read_text(encoding="utf-8")
                slots = _parse_markdown_slots(text)
                if slots:
                    from datetime import timezone as _tz
                    mtime_dt = datetime.fromtimestamp(os.path.getmtime(mp), tz=_tz.utc)
                    tzinfo = cur.tzinfo or timectx.now_in_bot_tz().tzinfo
                    mtime_date = mtime_dt.astimezone(tzinfo).date()
                    plan = StructuredDailyPlan(date=mtime_date.isoformat(), slots=slots)
                    return plan if _plan_valid_for_now(plan, cur) else None
            except OSError:
                pass
    return None


def _linearize_slots(slots: list[ScheduleSlot]) -> list[tuple[int, int, ScheduleSlot]]:
    """Convert slots into monotonic minute intervals starting from morning (allows post-midnight wrap)."""
    result: list[tuple[int, int, ScheduleSlot]] = []
    prev_start: int | None = None
    offset = 0
    for slot in slots:
        s_min = _hhmm_to_minutes(slot.start)
        if prev_start is not None and s_min < prev_start:
            offset += 1440
        abs_start = s_min + offset
        e_min = _hhmm_to_minutes(slot.end)
        abs_end = e_min + offset
        if abs_end <= abs_start:
            abs_end += 1440
        prev_start = s_min
        result.append((abs_start, abs_end, slot))
    return result


def _circadian_fallback_status(
    now: datetime,
    *,
    occupation: str | None = None,
    is_thai: bool | None = None,
) -> dict[str, Any]:
    occ = (occupation if occupation is not None else resolve_companion_occupation()).strip().lower()
    th = _is_thai_configured() if is_thai is None else bool(is_thai)
    hour = now.hour
    mins = hour * 60 + now.minute
    is_weekend = now.weekday() >= 5
    loc = ""

    if occ == "student":
        if 0 <= hour < 7:
            avail = "sleeping"
            act = "กำลังหลับพักผ่อนอยู่ในหอ/ห้องนอน" if th else "sleeping in dorm/bedroom"
            loc = "หอพัก/ห้องนอน" if th else "dorm / bedroom"
            end = "07:00"
        elif 7 <= hour < 9:
            avail = "free"
            act = "เพิ่งตื่น เตรียมตัวไปเรียน/อ่านหนังสือ" if th else "waking up and getting ready for class/study"
            loc = "หอพัก/ห้องพัก" if th else "dorm / room"
            end = "09:00"
        elif 9 <= hour < 12:
            avail = "light_busy"
            if is_weekend:
                act = "อ่านหนังสือทบทวนบทเรียนช่วงเช้า" if th else "reviewing study notes in the morning"
                loc = "หอพัก/คาเฟ่" if th else "dorm / study cafe"
            else:
                act = "เข้าเรียนช่วงเช้า / จดเลคเชอร์" if th else "attending morning class / taking notes"
                loc = "มหาลัย" if th else "campus"
            end = "12:00"
        elif 12 <= hour < 13:
            avail = "free"
            act = "พักเที่ยง หาอะไรกินกับเพื่อน" if th else "having lunch break"
            loc = "โรงอาหาร/ร้านใกล้มหาลัย" if th else "campus dining / nearby cafe"
            end = "13:00"
        elif 13 <= hour < 17:
            avail = "light_busy"
            if is_weekend:
                act = "อ่านหนังสือหรือทำการบ้านเบาๆ ช่วงบ่าย" if th else "studying lightly or relaxing in the afternoon"
                loc = "คาเฟ่/หอพัก" if th else "study cafe / dorm"
            else:
                act = "เรียนคลาสบ่าย / อ่านหนังสือในห้องสมุด" if th else "afternoon class / studying at the library"
                loc = "มหาลัย/ห้องสมุด" if th else "campus / library"
            end = "17:00"
        elif mins < 21 * 60 + 30:
            avail = "free"
            act = "เลิกเรียนแล้ว กลับมาพักผ่อนที่หอ หาข้าวเย็นกินหรือทบทวนงานเบาๆ" if th else "done with classes, relaxing in dorm and having dinner"
            loc = "หอพัก/ห้องพัก" if th else "dorm / room"
            end = "21:30"
        else:
            avail = "free"
            act = "พักผ่อนอยู่ห้อง เล่นมือถือ/เตรียมตัวเข้านอน" if th else "winding down in dorm/room before bed"
            loc = "หอพัก/ห้องนอน" if th else "dorm / bedroom"
            end = "23:59"
    else:
        if 0 <= hour < 7:
            avail = "sleeping"
            act = "กำลังหลับพักผ่อน" if th else "sleeping"
            end = "07:00"
        elif 7 <= hour < 9:
            avail = "free"
            act = "เพิ่งตื่นนอน เตรียมตัวรับเช้าวันใหม่" if th else "waking up and getting ready"
            end = "09:00"
        elif 9 <= hour < 18:
            avail = "light_busy"
            act = "ทำธุระ/ทำงานตามปกติของวันนี้" if th else "going about the day"
            end = "18:00"
        else:
            avail = "free"
            act = "พักผ่อนอยู่ห้อง ผ่อนคลายหลังจบวัน" if th else "winding down"
            end = "23:59"

    dmin, dmax = AVAILABILITY_DELAY_RANGES[avail]
    return {
        "time": now.strftime("%H:%M"),
        "start": f"{hour:02d}:00",
        "end": end,
        "activity": act,
        "location": loc,
        "availability": avail,
        "delay_range": [dmin, dmax],
        "mood": "",
        "weather": "",
        "holiday": "",
        "has_plan": False,
        "occupation": occ,
        "next_free_time": end if avail != "free" else now.strftime("%H:%M"),
    }


def get_current_activity(
    now: datetime | None = None,
    *,
    base_dir: str | Path | None = None,
    occupation: str | None = None,
) -> dict[str, Any]:
    """Return the companion's live activity, location, availability, and next free window."""
    cur = now or timectx.now_in_bot_tz()
    occ = (occupation if occupation is not None else resolve_companion_occupation()).strip().lower()
    plan = load_structured_plan(cur, base_dir=base_dir)
    if plan is None or not plan.slots:
        return _circadian_fallback_status(cur, occupation=occ)

    linear = _linearize_slots(plan.slots)
    first_start = linear[0][0]
    now_min = cur.hour * 60 + cur.minute
    now_abs = now_min + (1440 if now_min < first_start and linear[-1][1] >= 1440 else 0)

    chosen_idx = 0
    for idx, (s_abs, e_abs, _slot) in enumerate(linear):
        if s_abs <= now_abs < e_abs:
            chosen_idx = idx
            break
        if s_abs <= now_abs:
            chosen_idx = idx

    chosen = linear[chosen_idx][2]
    next_free = chosen.end
    if chosen.availability in ("free", "light_busy"):
        next_free = cur.strftime("%H:%M")
    else:
        for _s, _e, later in linear[chosen_idx + 1 :]:
            if later.availability in ("free", "light_busy"):
                next_free = later.start
                break

    return {
        "time": cur.strftime("%H:%M"),
        "start": chosen.start,
        "end": chosen.end,
        "activity": chosen.activity,
        "location": chosen.location,
        "availability": chosen.availability,
        "delay_range": [chosen.delay_min_sec, chosen.delay_max_sec],
        "mood": plan.mood,
        "weather": plan.weather,
        "holiday": plan.holiday,
        "has_plan": True,
        "occupation": occ,
        "next_free_time": next_free,
    }


def should_apply_busy_mode(
    availability: str,
    *,
    enabled: bool = True,
    crisis_active: bool = False,
    first_meet_active: bool = False,
    user_high_distress: bool = False,
    conflict_active: bool = False,
) -> bool:
    """Enforce Priority Override: Crisis > First-Meet > High Distress > Conflict > Busy/Sleeping."""
    if not enabled:
        return False
    if crisis_active or first_meet_active or user_high_distress or conflict_active:
        return False
    return str(availability or "").strip().lower() in ("busy", "commuting", "sleeping")


def _is_late_night_hhmm(hhmm: str) -> bool:
    m = _TIME_RE.search(str(hhmm or ""))
    if not m:
        return False
    mins = max(0, min(23, int(m.group(1)))) * 60 + max(0, min(59, int(m.group(2))))
    return mins >= (21 * 60 + 30) or mins < (5 * 60)


def build_life_status_directive(
    status: dict[str, Any],
    *,
    busy_mode_active: bool,
    is_thai: bool = False,
) -> str:
    """Render a compact volatile context directive for the companion's live life state."""
    if not status:
        return ""
    now_hhmm = status.get("time") or ""
    act = (status.get("activity") or "").strip()
    loc = (status.get("location") or "").strip()
    avail = str(status.get("availability") or "free")
    next_free = status.get("next_free_time") or status.get("end") or ""
    occ = str(status.get("occupation") or resolve_companion_occupation()).strip().lower()
    late_night = _is_late_night_hhmm(now_hhmm)

    where = f" ({loc})" if loc else ""
    parts: list[str] = []
    if is_thai:
        parts.append(f"🕒 สถานะชีวิตตอนนี้ ({now_hhmm}): {act}{where} [availability={avail}]")
        if occ == "student":
            parts.append("🎓 อาชีพปัจจุบัน: นักเรียน/นักศึกษา — ห้ามอ้างว่าทำงานออฟฟิศหรือมีเพื่อนร่วมงาน")
        if late_night:
            parts.append(
                "🌙 กฎเวลาช่วงดึก (หลัง 21:30 น.): ดึกแล้ว ห้ามพูดว่าจะเริ่มทำกิจกรรมที่ใช้เวลานานใน \"วันนี้/คืนนี้\" "
                "(เช่น อบคุกกี้ ซักผ้า หรือออกไปข้างนอก) ให้พูดเป็นแผนของ \"พรุ่งนี้\" แทน"
            )
        if busy_mode_active:
            if avail == "sleeping":
                parts.append(
                    "💤 ตอนนี้ดึกมาก/กำลังจะนอนหรือเพิ่งงัวเงียตื่น — ตอบสั้นๆ งัวเงียสมจริง "
                    "บอกว่าเดี๋ยวพักผ่อนหรือค่อยคุยต่อพรุ่งนี้อย่างอบอุ่น"
                )
            elif avail == "commuting":
                parts.append(
                    f"🚆 ตอนนี้กำลังเดินทางอยู่ (จะว่างอีกทีราว {next_free}) — ตอบสั้น กระชับ "
                    "แล้วบอกว่าจะทักกลับมาเล่าต่อตอนถึงที่หมาย"
                )
            else:
                parts.append(
                    f"⏳ ตอนนี้กำลังติดธุระ/เรียน/ทำงานอยู่ (จะว่างราว {next_free}) — ตอบสั้นๆ น่ารักๆ ไว้ก่อน "
                    "แล้วเดี๋ยวทักกลับมาคุยต่อเมื่อพ้นช่วงยุ่ง"
                )
        return "\n".join(parts)

    parts.append(f"🕒 Right now ({now_hhmm}): {act}{where} [availability={avail}]")
    if occ == "student":
        parts.append("🎓 Role anchor: You are a student — do NOT claim you work in an office or have coworkers.")
    if late_night:
        parts.append(
            "🌙 Late-night rule (21:30+): It's already late tonight — do NOT claim you're about to start "
            "long activities 'today/tonight' (like baking cookies, laundry, or going out). Frame them as plans for 'tomorrow' instead."
        )
    if busy_mode_active:
        if avail == "sleeping":
            parts.append(
                "💤 It's late / you're sleepy — keep your reply short and genuinely drowsy, "
                "letting them know you'll catch up properly once you're awake."
            )
        elif avail == "commuting":
            parts.append(
                f"🚆 You're commuting right now (free around {next_free}) — send a brief reply "
                "and let them know you'll text back once you arrive."
            )
        else:
            parts.append(
                f"⏳ You're currently busy (free around {next_free}) — keep this reply short and warm, "
                "and pick the conversation back up once you're free."
            )
    return "\n".join(parts)


class TodayStateLedger:
    """Per-day, per-session ledger of routine/state claims the companion already stated today."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self._path = state_ledger_path(base_dir)

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def _load_unlocked(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {"sessions": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("sessions"), dict):
                return raw
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return {"sessions": {}}

    @staticmethod
    def _normalize_claim(raw: str) -> str:
        return re.sub(r"\s+", " ", str(raw or "").strip())[:100]

    def get_claims(
        self,
        *,
        session_id: str = "default",
        now: datetime | None = None,
    ) -> list[str]:
        cur = now or timectx.now_in_bot_tz()
        today_str = cur.date().isoformat()
        sid = (session_id or "default").strip() or "default"
        with _STATE_LEDGER_LOCK:
            data = self._load_unlocked(self._path)
            entry = data.get("sessions", {}).get(sid)
            if not isinstance(entry, dict) or str(entry.get("date") or "") != today_str:
                return []
            claims = entry.get("claims")
            if not isinstance(claims, list):
                return []
            return [self._normalize_claim(c) for c in claims if self._normalize_claim(c)][:_MAX_TODAY_STATE_CLAIMS]

    def record_claims(
        self,
        claims: list[str],
        *,
        session_id: str = "default",
        now: datetime | None = None,
    ) -> list[str]:
        cleaned = [self._normalize_claim(c) for c in (claims or []) if self._normalize_claim(c)]
        if not cleaned:
            return self.get_claims(session_id=session_id, now=now)

        cur = now or timectx.now_in_bot_tz()
        today_str = cur.date().isoformat()
        sid = (session_id or "default").strip() or "default"

        with _STATE_LEDGER_LOCK:
            data = self._load_unlocked(self._path)
            sessions = dict(data.get("sessions") or {})
            entry = sessions.get(sid)
            if isinstance(entry, dict) and str(entry.get("date") or "") == today_str:
                existing = [
                    self._normalize_claim(c)
                    for c in (entry.get("claims") or [])
                    if self._normalize_claim(c)
                ]
            else:
                existing = []

            seen = {c.lower() for c in existing}
            merged = list(existing)
            for c in cleaned:
                low = c.lower()
                if low not in seen:
                    seen.add(low)
                    merged.append(c)

            merged = merged[-_MAX_TODAY_STATE_CLAIMS:]
            sessions[sid] = {"date": today_str, "claims": merged}
            if len(sessions) > 50:
                cutoff = (cur.date() - timedelta(days=7)).isoformat()
                sessions = {
                    k: v
                    for k, v in sessions.items()
                    if k == sid or (isinstance(v, dict) and str(v.get("date") or "") >= cutoff)
                }
            _atomic_write_text(
                self._path,
                json.dumps({"sessions": sessions}, indent=2, ensure_ascii=False) + "\n",
            )
            return merged

    def format_for_volatile(
        self,
        *,
        session_id: str = "default",
        is_thai: bool = False,
        now: datetime | None = None,
    ) -> str:
        claims = self.get_claims(session_id=session_id, now=now)
        if not claims:
            return ""
        lines = "\n".join(f"- {c}" for c in claims)
        if is_thai:
            return (
                "📝 กิจวัตร/สถานะของวันนี้ที่เธอพูดไปแล้ว (ห้ามทำซ้ำหรือพูดขัดตัวเอง):\n"
                f"{lines}\n"
                "(กฎ: ห้ามพูดทำกิจวัตรเดิมซ้ำอีกรอบ เช่น อาบน้ำรอบสอง และถ้าเคยบอกว่าจะเข้านอนแล้วแต่ยังคุยต่อ "
                "ให้แซวตัวเองขำๆ เช่น \"ไหนบอกจะนอนไง คุยเพลินเลย\" แทนการทำเหมือนไม่เคยพูด)"
            )
        return (
            "📝 Today's self-state claims you already stated (NEVER repeat or contradict):\n"
            f"{lines}\n"
            "(Rule: Never repeat a completed routine like showering a second time. If you already said "
            "you're going to sleep but are still chatting, playfully tease yourself about staying up instead of contradicting it.)"
        )


def _load_callbacks_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError, ValueError):
        return []


def _save_callbacks_unlocked(path: Path, items: list[dict[str, Any]]) -> None:
    _atomic_write_text(path, json.dumps(items, indent=2, ensure_ascii=False) + "\n")


def _parse_due_time(next_free_hhmm: str, now: datetime) -> datetime:
    m = _TIME_RE.search(str(next_free_hhmm or ""))
    if not m:
        return now + timedelta(minutes=25)
    hh = max(0, min(23, int(m.group(1))))
    mm = max(0, min(59, int(m.group(2))))
    candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    # Cap overly distant fallback (> 8 hours) only if it wrapped unexpectedly? Keep real schedule,
    # except avoid queuing more than 12 hours ahead.
    if (candidate - now) > timedelta(hours=12):
        candidate = now + timedelta(minutes=45)
    return candidate


def enqueue_delayed_callback(
    *,
    session_id: str,
    channel: str,
    target_id: str,
    topic_summary: str,
    next_free_hhmm: str = "",
    now: datetime | None = None,
    base_dir: str | Path | None = None,
) -> PendingCallback:
    """Queue a single pending callback per session when replying in Busy Mode."""
    cur = now or timectx.now_in_bot_tz()
    due_dt = _parse_due_time(next_free_hhmm, cur)
    cb = PendingCallback(
        id=uuid.uuid4().hex[:10],
        session_id=session_id,
        channel=channel,
        target_id=str(target_id),
        topic_summary=(topic_summary or "").strip()[:160] or "earlier chat",
        created_at=cur.isoformat(timespec="seconds"),
        due_after=due_dt.isoformat(timespec="seconds"),
        delivered=False,
    )
    path = callbacks_path(base_dir)
    with _CALLBACK_LOCK:
        items = _load_callbacks_unlocked(path)
        # Keep only one undelivered callback per session so we never spam on wakeup.
        items = [
            it for it in items
            if it.get("delivered") or it.get("session_id") != session_id
        ]
        items.append(cb.to_dict())
        _save_callbacks_unlocked(path, items[-40:])
    return cb


def get_due_callbacks(
    now: datetime | None = None,
    *,
    session_id: str | None = None,
    base_dir: str | Path | None = None,
) -> list[PendingCallback]:
    """Return undelivered callbacks whose ``due_after`` timestamp has passed."""
    cur = now or timectx.now_in_bot_tz()
    path = callbacks_path(base_dir)
    with _CALLBACK_LOCK:
        items = _load_callbacks_unlocked(path)
    due: list[PendingCallback] = []
    for it in items:
        if it.get("delivered"):
            continue
        if session_id and it.get("session_id") != session_id:
            continue
        try:
            due_dt = datetime.fromisoformat(str(it.get("due_after") or ""))
            if due_dt.tzinfo is not None and cur.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=None)
            elif due_dt.tzinfo is None and cur.tzinfo is not None:
                due_dt = due_dt.replace(tzinfo=cur.tzinfo)
        except ValueError:
            continue
        if due_dt <= cur:
            due.append(
                PendingCallback(
                    id=str(it.get("id") or ""),
                    session_id=str(it.get("session_id") or ""),
                    channel=str(it.get("channel") or ""),
                    target_id=str(it.get("target_id") or ""),
                    topic_summary=str(it.get("topic_summary") or ""),
                    created_at=str(it.get("created_at") or ""),
                    due_after=str(it.get("due_after") or ""),
                    delivered=bool(it.get("delivered", False)),
                )
            )
    return due


def mark_callback_delivered(
    callback_id: str,
    *,
    base_dir: str | Path | None = None,
) -> bool:
    """Mark a queued delayed callback as delivered."""
    path = callbacks_path(base_dir)
    with _CALLBACK_LOCK:
        items = _load_callbacks_unlocked(path)
        changed = False
        for it in items:
            if it.get("id") == callback_id and not it.get("delivered"):
                it["delivered"] = True
                changed = True
        if changed:
            _save_callbacks_unlocked(path, items)
        return changed


def clear_pending_callbacks(
    session_id: str,
    *,
    base_dir: str | Path | None = None,
) -> int:
    """Cancel undelivered delayed callbacks for *session_id* (Priority Override / active chat)."""
    if not session_id:
        return 0
    path = callbacks_path(base_dir)
    with _CALLBACK_LOCK:
        items = _load_callbacks_unlocked(path)
        kept = [
            it for it in items
            if it.get("delivered") or it.get("session_id") != session_id
        ]
        removed = len(items) - len(kept)
        if removed:
            _save_callbacks_unlocked(path, kept)
        return removed


__all__ = [
    "AVAILABILITY_DELAY_RANGES",
    "AVAILABILITY_STATES",
    "PendingCallback",
    "ScheduleSlot",
    "StructuredDailyPlan",
    "TodayStateLedger",
    "build_life_status_directive",
    "callbacks_path",
    "clear_pending_callbacks",
    "enqueue_delayed_callback",
    "get_current_activity",
    "get_due_callbacks",
    "infer_availability_from_text",
    "load_structured_plan",
    "mark_callback_delivered",
    "normalize_availability",
    "parse_llm_plan_output",
    "plan_json_path",
    "plan_md_path",
    "render_plan_markdown",
    "resolve_companion_occupation",
    "save_structured_plan",
    "should_apply_busy_mode",
    "state_ledger_path",
]
