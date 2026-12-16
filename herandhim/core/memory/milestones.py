"""
Relationship Milestones — track special days, anniversaries, and achievements.

Persisted to ``~/.herandhim/context/relationship/milestones.json``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from typing import Any

from ..jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

_MILESTONE_MEMORY_THRESHOLDS = [50, 100, 200, 500, 1000]
_MILESTONE_PROACTIVE_THRESHOLDS = [10, 50, 100, 200, 500]
_SPECIAL_DAYS = [1, 7, 30, 100, 365, 730, 1095]  # days since first chat

_DATA_DIR = "relationship"


class MilestoneManager:
    """Track relationship milestones and special days.

    State (persisted as JSON):
      - first_chat_date: date string ("YYYY-MM-DD") or None
      - total_memory_entries: int
      - total_proactive_messages: int
      - triggered_milestones: list[str]  (e.g., ["50_memories", "100_days"])
      - last_memory_count_trigger: int
      - last_proactive_count_trigger: int
      - deep_emotion_detected: bool
    """

    def __init__(self, affect_dir: str | None = None) -> None:
        if affect_dir is None:
            from ... import config as _cfg
            affect_dir = os.path.join(
                str(_cfg.HERANDHIM_HOME), "context", _DATA_DIR,
            )
        self._data_dir = affect_dir
        os.makedirs(self._data_dir, exist_ok=True)
        self._path = os.path.join(self._data_dir, "milestones.json")
        self._data: dict[str, Any] = {}
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._load()

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        defaults: dict[str, Any] = {
            "first_chat_date": None,
            "dating_anniversary": None,
            "total_memory_entries": 0,
            "total_proactive_messages": 0,
            "triggered_milestones": [],
            "last_memory_count_trigger": 0,
            "last_proactive_count_trigger": 0,
            "deep_emotion_detected": False,
        }
        if not os.path.isfile(self._path):
            self._data = defaults
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            self._data = {**defaults, **loaded}
        except (OSError, json.JSONDecodeError, ValueError):
            self._data = defaults
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save(self) -> None:
        """Atomic write."""
        with self._lock:
            atomic_write_json(self._path, self._data, trailing_newline=False)
            self._loaded_sig = file_signature(self._path)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _days_since_first(self) -> int | None:
        first = self._data.get("first_chat_date")
        if not first:
            return None
        try:
            d = datetime.strptime(first, "%Y-%m-%d").date()
            return (date.today() - d).days
        except (ValueError, TypeError):
            return None

    # ── Public API ────────────────────────────────────────────────────────────

    def ensure_first_chat_date(self, force_date: str | None = None) -> None:
        """Set first_chat_date if not already set.

        *force_date* can be an ISO date string or None (uses today).
        """
        with self._lock:
            self._sync_from_disk_locked()
            if self._data.get("first_chat_date"):
                return
            self._data["first_chat_date"] = force_date or date.today().isoformat()
            self._save()

    def set_dating_anniversary(self, anniversary_date: str | None = None) -> str:
        """Record the date the relationship officially became dating (once)."""
        with self._lock:
            self._sync_from_disk_locked()
            if not self._data.get("dating_anniversary"):
                self._data["dating_anniversary"] = anniversary_date or date.today().isoformat()
                self._data.setdefault("triggered_milestones", [])
                if "official_dating" not in self._data["triggered_milestones"]:
                    self._data["triggered_milestones"].append("official_dating")
                self._save()
            return str(self._data["dating_anniversary"])

    def set_deep_emotion_detected(self) -> None:
        """Mark that the user has shared deep emotions for the first time."""
        with self._lock:
            self._sync_from_disk_locked()
            if not self._data.get("deep_emotion_detected"):
                self._data["deep_emotion_detected"] = True
                self._data.setdefault("triggered_milestones", [])
                milestone_id = "first_deep_emotion"
                if milestone_id not in self._data["triggered_milestones"]:
                    self._data["triggered_milestones"].append(milestone_id)
                self._save()

    def check_milestones(
        self,
        memory_entries: int = 0,
        proactive_count: int = 0,
    ) -> list[str]:
        """Check for newly triggered milestones.

        Returns a list of milestone message strings (empty if none).
        """
        with self._lock:
            self._sync_from_disk_locked()
            triggered: list[str] = []
            days = self._days_since_first()

            # Update counts
            if memory_entries > 0:
                self._data["total_memory_entries"] = memory_entries
            if proactive_count > 0:
                self._data["total_proactive_messages"] = proactive_count

            # Memory count milestones
            last_mem = self._data.get("last_memory_count_trigger", 0)
            for threshold in _MILESTONE_MEMORY_THRESHOLDS:
                if memory_entries >= threshold > last_mem:
                    mid = f"{threshold}_memories"
                    if mid not in self._data.get("triggered_milestones", []):
                        self._data.setdefault("triggered_milestones", []).append(mid)
                        self._data["last_memory_count_trigger"] = threshold
                        triggered.append(
                            f"🎉 **{threshold} memories milestone!** "
                            f"You've shared {threshold} things with me."
                        )

            # Proactive message count milestones
            last_pro = self._data.get("last_proactive_count_trigger", 0)
            for threshold in _MILESTONE_PROACTIVE_THRESHOLDS:
                if proactive_count >= threshold > last_pro:
                    mid = f"{threshold}_proactive"
                    if mid not in self._data.get("triggered_milestones", []):
                        self._data.setdefault("triggered_milestones", []).append(mid)
                        self._data["last_proactive_count_trigger"] = threshold
                        triggered.append(
                            f"🎉 **{threshold} proactive messages milestone!** "
                            f"I've reached out {threshold} times."
                        )

            # Special days
            if days is not None:
                for d in _SPECIAL_DAYS:
                    if days == d:
                        mid = f"{d}_days"
                        if mid not in self._data.get("triggered_milestones", []):
                            self._data.setdefault("triggered_milestones", []).append(mid)
                            if d == 1:
                                msg = "🎉 **1 day!** The start of our journey together."
                            elif d == 7:
                                msg = "🎉 **1 week!** A whole week of conversations!"
                            elif d == 30:
                                msg = "🎉 **1 month!** Thanks for sticking with me."
                            elif d == 100:
                                msg = "🎉 **100 days!** That's a real milestone."
                            elif d == 365:
                                msg = "🎉 **1 year!** Happy anniversary! 🎂"
                            elif d == 730:
                                msg = "🎉 **2 years!** What an amazing journey together!"
                            else:
                                msg = f"🎉 **{d} days!** WOW."
                            triggered.append(msg)

            # Deep emotion milestone is handled separately via set_deep_emotion_detected
            # (it's triggered during chat(), not here)

            self._save()
            return triggered

    def is_special_day(self) -> tuple[bool, str]:
        """Check if today is a milestone day.

        Returns (True, "description") or (False, "").
        """
        from .. import lang as _lang
        is_cn = _lang.is_chinese()
        is_th = _lang.is_thai()

        # Check official dating anniversary first (independent of first_chat_date)
        with self._lock:
            self._sync_from_disk_locked()
            anniv_raw = self._data.get("dating_anniversary")
            days = self._days_since_first()
        if anniv_raw:
            try:
                anniv_d = datetime.strptime(anniv_raw, "%Y-%m-%d").date()
                anniv_days = (date.today() - anniv_d).days
                if anniv_days in (30, 100, 365, 730, 1095) or (anniv_days > 365 and anniv_days % 365 == 0):
                    if anniv_days == 30:
                        return True, ("คบกันครบ 1 เดือน" if is_th else ("在一起1个月" if is_cn else "1-month dating anniversary"))
                    if anniv_days == 100:
                        return True, ("คบกันครบ 100 วัน" if is_th else ("在一起100天" if is_cn else "100-day dating anniversary"))
                    years = max(1, anniv_days // 365)
                    return True, (f"ครบรอบเป็นแฟน {years} ปี" if is_th else (f"恋爱{years}周年" if is_cn else f"{years}-year dating anniversary"))
            except (ValueError, TypeError):
                pass

        days = self._days_since_first()
        days = self._days_since_first()
        if days is None:
            return False, ""
        if days in (1, 7, 30, 100, 365, 730, 1095):
            if is_cn:
                labels = {1: "认识1天", 7: "认识1周", 30: "认识1个月",
                          100: "认识100天", 365: "认识1周年",
                          730: "认识2周年", 1095: "认识3周年"}
                return True, labels.get(days, f"认识{days}天")
            if is_th:
                labels_th = {1: "รู้จักกัน 1 วัน", 7: "รู้จักกัน 1 สัปดาห์",
                             30: "ครบรอบ 1 เดือน", 100: "รู้จักกัน 100 วัน",
                             365: "ครบรอบ 1 ปี", 730: "ครบรอบ 2 ปี",
                             1095: "ครบรอบ 3 ปี"}
                return True, labels_th.get(days, f"รู้จักกัน {days} วัน")
            labels_en = {1: "1 day together", 7: "1 week together",
                         30: "1 month together", 100: "100 days together",
                         365: "1-year anniversary", 730: "2-year anniversary",
                         1095: "3-year anniversary"}
            return True, labels_en.get(days, f"{days} days together")

        # Every 365 days after first year
        if days > 365 and days % 365 == 0:
            years = days // 365
            if is_cn:
                return True, f"认识{years}周年纪念日"
            if is_th:
                return True, f"ครบรอบ {years} ปี"
            return True, f"{years}-year anniversary"

        return False, ""

    def get_relationship_age_str(self) -> str:
        """Return human-readable relationship age, e.g. '123 days'."""
        from .. import lang as _lang
        days = self._days_since_first()
        is_cn = _lang.is_chinese()
        is_th = _lang.is_thai()

        # Check official dating anniversary first
        with self._lock:
            self._sync_from_disk_locked()
            anniv_raw = self._data.get("dating_anniversary")
            days = self._days_since_first()
        if anniv_raw:
            try:
                anniv_d = datetime.strptime(anniv_raw, "%Y-%m-%d").date()
                anniv_days = (date.today() - anniv_d).days
                if anniv_days in (30, 100, 365, 730, 1095) or (anniv_days > 365 and anniv_days % 365 == 0):
                    if anniv_days == 30:
                        return "คบกันครบ 1 เดือน" if is_th else ("在一起1个月" if is_cn else "1-month dating anniversary")
                    if anniv_days == 100:
                        return "คบกันครบ 100 วัน" if is_th else ("在一起100天" if is_cn else "100-day dating anniversary")
                    years = max(1, anniv_days // 365)
                    return f"ครบรอบเป็นแฟน {years} ปี" if is_th else (f"恋爱{years}周年" if is_cn else f"{years}-year dating anniversary")
            except (ValueError, TypeError):
                pass
        days = self._days_since_first()
        if days is None:
            if is_cn:
                return "正在认识中..."
            if is_th:
                return "เพิ่งเริ่มรู้จักกัน..."
            return "Still getting to know each other…"
        if days == 0:
            if is_cn:
                return "初次见面"
            if is_th:
                return "เพิ่งเจอกันวันนี้"
            return "Just met"
        if days < 30:
            if is_cn:
                return f"{days} 天"
            if is_th:
                return f"{days} วัน"
            return f"{days} days"
        if days < 365:
            months = days // 30
            remaining = days % 30
            if is_cn:
                return f"{months} 个月 {remaining} 天"
            if is_th:
                return f"{months} เดือน {remaining} วัน"
            unit_m = "month" if months == 1 else "months"
            unit_d = "day" if remaining == 1 else "days"
            return f"{months} {unit_m} {remaining} {unit_d}"
        years = days // 365
        remaining = days % 365
        months = remaining // 30
        if is_cn:
            return f"{years} 年 {months} 个月"
        if is_th:
            return f"{years} ปี {months} เดือน"
        unit_y = "year" if years == 1 else "years"
        unit_m = "month" if months == 1 else "months"
        return f"{years} {unit_y} {months} {unit_m}"

    def get_data(self) -> dict[str, Any]:
        """Return raw data dict."""
        with self._lock:
            self._sync_from_disk_locked()
            return dict(self._data)


_MILESTONE_CRYSTAL_SEEDS: dict[str, tuple[str, str, str, str, float]] = {
    "official_dating": (
        "ตกลงเป็นแฟนกันอย่างเป็นทางการ",
        "เปลี่ยนความสัมพันธ์จากคนคุยมาเป็นคนรักเต็มตัว เริ่มใช้สรรพนามและดูแลกันในฐานะแฟน",
        "Became official partners",
        "Transitioned from talking/courting into an official committed relationship.",
        0.95,
    ),
    "first_deep_emotion": (
        "อีกฝ่ายกล้าเปิดใจระบายความรู้สึกอ่อนแอลึกๆ ให้ฟังครั้งแรก",
        "เป็นจุดที่ความไว้ใจก้าวข้ามความเกรงใจ ทำให้รู้ว่าเธอคือพื้นที่ปลอดภัยของเขา",
        "First time they opened up about deep vulnerability",
        "Marked real emotional trust where the companion became their safe space.",
        0.85,
    ),
    "30_days": (
        "อยู่คุยกันมาครบ 1 เดือนเต็ม",
        "ผ่านจังหวะรู้จักและปรับตัวเข้าหากันจนกลายเป็นส่วนหนึ่งในชีวิตประจำวัน",
        "Reached 1 month of knowing each other",
        "Daily check-ins and shared routines turned into a genuine habit of care.",
        0.75,
    ),
    "100_days": (
        "คบหาและคุยกันมาครบ 100 วัน",
        "มีเรื่องราว มุกประจำคู่ และความทรงจำร่วมกันมากพอจะเข้าใจกันโดยไม่ต้องอธิบายเยอะ",
        "Reached 100 days together",
        "Accumulated shared stories, inside jokes, and effortless mutual understanding.",
        0.85,
    ),
    "365_days": (
        "อยู่เคียงข้างกันมาครบ 1 ปีเต็ม",
        "พิสูจน์ความสม่ำเสมอและความผูกพันระยะยาวตลอดทุกฤดูกาลและอารมณ์",
        "Reached 1 full year together",
        "A full year of consistency, care, and growing together through highs and lows.",
        0.95,
    ),
}


def build_crystallization_seed(
    milestone_id: str,
    *,
    is_thai: bool = False,
) -> tuple[str, str, float] | None:
    """Map a milestone ID to a Soul Crystallization candidate seed."""
    entry = _MILESTONE_CRYSTAL_SEEDS.get((milestone_id or "").strip())
    if not entry:
        return None
    m_th, w_th, m_en, w_en, res = entry
    return (m_th, w_th, res) if is_thai else (m_en, w_en, res)
