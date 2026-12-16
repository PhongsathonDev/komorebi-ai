"""
Co-Experience Engine — Body Doubling / Focus Buddy & Shared Media Mode (Phase 8.3).

Supports:
  1. **Focus / Study Buddy (Body Doubling)**:
     - Starts a quiet focus round (default 25 min, clamped 10–90 min; 25–50 min ideal).
     - While active and before ``check_in_at``, suppresses noisy casual proactive
       check-ins via ``is_quiet_focus_active`` and guides the companion to stay brief
       so the user isn't distracted.
     - Once ``check_in_at`` arrives, queues a ``co_experience`` break check-in
       (stretch, drink water, quick encouragement) through the Unified Proactive Gate.
  2. **Watch / Listen Together Mode** (``watch_party`` | ``listen_party``):
     - Tracks what the couple is watching or listening to together so replies feel
       present and shared without adding persistent prompt bloat once ended.

Storage: ``context/co_experience.json`` (atomic writes, thread-safe).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any
import uuid

from .. import config

_lock = threading.Lock()
_VALID_MODES = frozenset({"focus", "watch_party", "listen_party"})
_VALID_STATUSES = frozenset({"active", "break", "completed", "cancelled"})


def _to_naive_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip())
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except (TypeError, ValueError):
        return None


@dataclass
class CoExperienceSession:
    id: str
    session_id: str
    mode: str  # "focus" | "watch_party" | "listen_party"
    title: str = ""
    started_at: str = ""
    duration_minutes: int = 25
    check_in_at: str = ""
    status: str = "active"  # "active" | "break" | "completed" | "cancelled"
    round_num: int = 1
    check_in_sent: bool = False
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_SESSION_FIELDS = frozenset(f.name for f in fields(CoExperienceSession))


class CoExperienceStore:
    """Thread-safe JSON store for active co-experience sessions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return config.HERANDHIM_HOME / "context" / "co_experience.json"

    def _load_unlocked(self) -> list[CoExperienceSession]:
        p = self.path
        if not p.is_file():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            out: list[CoExperienceSession] = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                filtered = {k: v for k, v in item.items() if k in _SESSION_FIELDS}
                if "id" in filtered and "session_id" in filtered and "mode" in filtered:
                    out.append(CoExperienceSession(**filtered))
            return out
        except (OSError, json.JSONDecodeError, TypeError):
            return []

    def _save_unlocked(self, items: list[CoExperienceSession]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump([asdict(x) for x in items[-30:]], fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp_name, p)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass

    @staticmethod
    def _expire_stale_unlocked(items: list[CoExperienceSession], cur: datetime) -> bool:
        changed = False
        cutoff = timedelta(hours=6)
        for item in items:
            if item.status == "active" and item.check_in_at:
                dt = _parse_iso(item.check_in_at)
                if dt is not None and (cur - dt) > cutoff:
                    item.status = "completed"
                    changed = True
        return changed

    def start_focus(
        self,
        session_id: str,
        *,
        title: str = "",
        duration_minutes: int = 25,
        notes: str = "",
        now: datetime | None = None,
    ) -> CoExperienceSession:
        cur = _to_naive_now(now)
        sid = session_id or "default"
        mins = max(10, min(90, int(duration_minutes or 25)))
        check_in_dt = cur + timedelta(minutes=mins)

        with _lock:
            items = self._load_unlocked()
            self._expire_stale_unlocked(items, cur)
            round_num = 1
            for item in items:
                if item.session_id == sid and item.status in ("active", "break"):
                    if item.mode == "focus":
                        round_num = max(round_num, int(item.round_num) + 1)
                    item.status = "completed"
            entry = CoExperienceSession(
                id=uuid.uuid4().hex[:10],
                session_id=sid,
                mode="focus",
                title=(title or "").strip()[:120] or "Focus Session",
                started_at=cur.isoformat(timespec="seconds"),
                duration_minutes=mins,
                check_in_at=check_in_dt.isoformat(timespec="seconds"),
                status="active",
                round_num=round_num,
                check_in_sent=False,
                notes=(notes or "").strip()[:200],
            )
            items.append(entry)
            self._save_unlocked(items)
            return entry

    def start_media_party(
        self,
        session_id: str,
        *,
        mode: str = "watch_party",
        title: str = "",
        duration_minutes: int = 60,
        notes: str = "",
        now: datetime | None = None,
    ) -> CoExperienceSession:
        cur = _to_naive_now(now)
        sid = session_id or "default"
        norm_mode = mode if mode in ("watch_party", "listen_party") else "watch_party"
        mins = max(10, min(240, int(duration_minutes or 60)))
        check_in_dt = cur + timedelta(minutes=mins)

        with _lock:
            items = self._load_unlocked()
            self._expire_stale_unlocked(items, cur)
            for item in items:
                if item.session_id == sid and item.status in ("active", "break"):
                    item.status = "completed"
            entry = CoExperienceSession(
                id=uuid.uuid4().hex[:10],
                session_id=sid,
                mode=norm_mode,
                title=(title or "").strip()[:120] or ("Movie Night" if norm_mode == "watch_party" else "Listening Session"),
                started_at=cur.isoformat(timespec="seconds"),
                duration_minutes=mins,
                check_in_at=check_in_dt.isoformat(timespec="seconds"),
                status="active",
                round_num=1,
                check_in_sent=False,
                notes=(notes or "").strip()[:200],
            )
            items.append(entry)
            self._save_unlocked(items)
            return entry

    def get_active(self, session_id: str, now: datetime | None = None) -> CoExperienceSession | None:
        cur = _to_naive_now(now)
        sid = session_id or "default"
        with _lock:
            items = self._load_unlocked()
            if self._expire_stale_unlocked(items, cur):
                self._save_unlocked(items)
            for item in reversed(items):
                if item.session_id == sid and item.status == "active":
                    return item
        return None

    def end_session(
        self,
        session_id: str,
        *,
        status: str = "completed",
        now: datetime | None = None,
    ) -> CoExperienceSession | None:
        cur = _to_naive_now(now)
        sid = session_id or "default"
        norm_status = status if status in _VALID_STATUSES else "completed"
        with _lock:
            items = self._load_unlocked()
            self._expire_stale_unlocked(items, cur)
            stopped: CoExperienceSession | None = None
            for item in reversed(items):
                if item.session_id == sid and item.status in ("active", "break"):
                    item.status = norm_status
                    if stopped is None:
                        stopped = item
            if stopped is not None:
                self._save_unlocked(items)
            return stopped

    def is_quiet_focus_active(self, session_id: str, now: datetime | None = None) -> bool:
        """True during a focus round before ``check_in_at`` (suppresses casual nudges)."""
        cur = _to_naive_now(now)
        active = self.get_active(session_id, now=cur)
        if active is None or active.mode != "focus":
            return False
        check_dt = _parse_iso(active.check_in_at)
        if check_dt is None:
            return False
        return cur < check_dt

    def due_check_ins(
        self,
        now: datetime | None = None,
        *,
        session_id: str | None = None,
    ) -> list[CoExperienceSession]:
        cur = _to_naive_now(now)
        with _lock:
            items = self._load_unlocked()
            if self._expire_stale_unlocked(items, cur):
                self._save_unlocked(items)
        due: list[CoExperienceSession] = []
        for item in items:
            if item.status != "active" or item.check_in_sent:
                continue
            if session_id is not None and item.session_id != session_id:
                continue
            check_dt = _parse_iso(item.check_in_at)
            if check_dt is not None and cur >= check_dt:
                due.append(item)
        return due

    def mark_check_in_sent(self, co_id: str, now: datetime | None = None) -> bool:
        cur = _to_naive_now(now)
        with _lock:
            items = self._load_unlocked()
            changed = False
            for item in items:
                if item.id == co_id:
                    item.check_in_sent = True
                    item.status = "break" if item.mode == "focus" else "completed"
                    changed = True
                    break
            if changed:
                self._save_unlocked(items)
            return changed

    def format_for_volatile(
        self,
        session_id: str,
        *,
        is_thai: bool = True,
        now: datetime | None = None,
    ) -> str:
        cur = _to_naive_now(now)
        active = self.get_active(session_id, now=cur)
        if active is None:
            return ""
        check_dt = _parse_iso(active.check_in_at)
        rem_min = max(0, int((check_dt - cur).total_seconds() // 60)) if check_dt else active.duration_minutes

        if active.mode == "focus":
            if is_thai:
                return (
                    f"\n## 🎧 โหมดนั่งทำงาน/อ่านหนังสือเป็นเพื่อน (รอบที่ {active.round_num})\n"
                    f"- กำลังโฟกัส: {active.title} (เหลืออีก ~{rem_min} นาที)\n"
                    "- ตอบสั้นๆ เงียบๆ ให้กำลังใจเบาๆ อย่าชวนคุยยาวจนอีกฝ่ายหลุดโฟกัส"
                )
            return (
                f"\n## 🎧 Body-Doubling Focus Mode (Round {active.round_num})\n"
                f"- Focusing on: {active.title} (~{rem_min} min left)\n"
                "- Keep replies ultra-brief and quiet so you don't break their focus."
            )

        if active.mode == "watch_party":
            if is_thai:
                return (
                    f"\n## 🍿 โหมดดูหนัง/ซีรีส์ด้วยกัน\n"
                    f"- กำลังดู: {active.title}\n"
                    "- อินและเม้าท์มอยตามจังหวะที่อีกฝ่ายเล่าเหมือนนั่งดูข้างๆ กัน (แต่อย่าสปอยล์ถ้าเขาไม่ได้ถาม)"
                )
            return (
                f"\n## 🍿 Watch-Together Mode\n"
                f"- Watching: {active.title}\n"
                "- React and banter warmly like you're watching side-by-side (never spoil unasked)."
            )

        # listen_party
        if is_thai:
            return (
                f"\n## 🎵 โหมดฟังเพลงด้วยกัน\n"
                f"- กำลังฟัง: {active.title}\n"
                "- แชร์ฟีลเพลงและความรู้สึกเบาๆ เหมือนนั่งฟังหูฟังข้างๆ กัน"
            )
        return (
            f"\n## 🎵 Listening-Together Mode\n"
            f"- Listening to: {active.title}\n"
            "- Riff on the vibe and mood naturally like sharing earbuds."
        )


__all__ = [
    "CoExperienceSession",
    "CoExperienceStore",
]
