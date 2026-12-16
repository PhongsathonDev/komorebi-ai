"""
Personal dates — the user's real-life calendar the companion must not miss.

Birthdays, anniversaries, exams, interviews, flights, a friend's wedding…
Previously these lived as flat memory strings recalled only if BM25 happened
to rank them that turn — so she'd forget your birthday unless you mentioned
it the same week. Cultural holidays had a scanned calendar; the user's own
dates did not. This module gives personal dates the same treatment:

  - The LLM records them via the ``remember_date`` tool the moment they come
    up in chat ("my birthday is March 3rd", "面试在周四").
  - Every turn, the volatile context scans for dates within the next 7 days
    and injects them so she anticipates ("your interview is tomorrow —
    nervous?") and never misses the day itself.
  - The proactive scheduler checks today's hits first, so a birthday wish
    preempts a generic check-in.

Storage: one JSON file under the tenant's context dir (same durability class
as milestones/relationship state; included in the groups/compaction backup
path only if placed there, so we keep it under context/memory which ships
alongside the rest of her memory).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta

from . import timectx
from .jsonl_utils import atomic_write_json

logger = logging.getLogger(__name__)
_DATES_LOCK = threading.RLock()


def _store_path() -> str:
    from .. import config
    return os.path.join(str(config.HERANDHIM_HOME), "context", "memory",
                        "personal_dates.json")


def _bot_naive_now(now: datetime | None = None) -> datetime:
    dt = now or timectx.now_in_bot_tz()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


@dataclass
class PersonalDate:
    id: str
    date: str            # "YYYY-MM-DD"; recurring entries match on MM-DD yearly
    label: str           # "their birthday", "面试(新公司)"
    recurring: bool = False
    created: str = field(default_factory=lambda: _bot_naive_now().isoformat(timespec="seconds"))
    check_in_after: str = ""
    checked_in_at: str = ""
    kind: str = "date"   # "date" | "appointment" | "health" | "ephemeral"
    note: str = ""


_PERSONAL_DATE_FIELDS = frozenset(f.name for f in fields(PersonalDate))
_VALID_DATE_KINDS = frozenset({"date", "appointment", "health", "ephemeral"})


def _parse_iso_naive(raw: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(raw).strip())
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except (TypeError, ValueError):
        return None


class PersonalDates:
    """Tiny JSON-backed store; all ops are best-effort and atomic-write."""

    def __init__(self, path: str | None = None) -> None:
        self._path = path or _store_path()

    # ── persistence ────────────────────────────────────────────────────

    def _load(self) -> list[PersonalDate]:
        with _DATES_LOCK:
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                out: list[PersonalDate] = []
                for d in raw:
                    if not isinstance(d, dict):
                        continue
                    filtered = {k: v for k, v in d.items() if k in _PERSONAL_DATE_FIELDS}
                    if "id" in filtered and "date" in filtered and "label" in filtered:
                        out.append(PersonalDate(**filtered))
                return out
            except (OSError, json.JSONDecodeError, TypeError):
                return []

    def _save(self, items: list[PersonalDate]) -> None:
        with _DATES_LOCK:
            atomic_write_json(self._path, [asdict(i) for i in items], trailing_newline=False)

    # ── public API ─────────────────────────────────────────────────────

    def add(
        self,
        date_str: str,
        label: str,
        recurring: bool = False,
        *,
        check_in_after: str = "",
        kind: str = "date",
        note: str = "",
    ) -> PersonalDate:
        # Validate/normalize the date early — a bad date silently never firing
        # is exactly the failure mode this module exists to kill.
        d = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        norm_label = label.strip()
        norm_kind = kind if kind in _VALID_DATE_KINDS else "date"
        norm_check_in = ""
        if check_in_after:
            dt = _parse_iso_naive(check_in_after)
            if dt is not None:
                norm_check_in = dt.isoformat(timespec="seconds")
        with _DATES_LOCK:
            items = self._load()
            # Same label+date → update rather than duplicate.
            for it in items:
                if it.label == norm_label and it.date == d.isoformat():
                    it.recurring = recurring
                    if norm_check_in:
                        it.check_in_after = norm_check_in
                        it.checked_in_at = ""
                    if kind in _VALID_DATE_KINDS:
                        it.kind = norm_kind
                    if note:
                        it.note = note.strip()[:240]
                    self._save(items)
                    return it
            item = PersonalDate(
                id=uuid.uuid4().hex[:8],
                date=d.isoformat(),
                label=norm_label,
                recurring=recurring,
                check_in_after=norm_check_in,
                kind=norm_kind,
                note=(note or "").strip()[:240],
            )
            items.append(item)
            self._save(items)
            return item

    def add_ephemeral_followup(
        self,
        label: str,
        *,
        check_in_after: str | datetime,
        kind: str = "ephemeral",
        note: str = "",
        event_date: str | None = None,
    ) -> PersonalDate:
        """Record or update a short-term follow-up (dentist, back pain, etc.)."""
        norm_label = (label or "").strip()[:120]
        if not norm_label:
            raise ValueError("Follow-up label is required.")

        if isinstance(check_in_after, datetime):
            dt = check_in_after.replace(tzinfo=None) if check_in_after.tzinfo else check_in_after
        else:
            dt = _parse_iso_naive(check_in_after)
            if dt is None:
                raise ValueError(f"Invalid check_in_after timestamp: {check_in_after!r}")
        check_in_iso = dt.isoformat(timespec="seconds")
        date_val = (event_date or dt.date().isoformat()).strip()
        norm_kind = kind if kind in _VALID_DATE_KINDS else "ephemeral"
        norm_note = (note or "").strip()[:240]

        with _DATES_LOCK:
            items = self._load()
            key_lower = norm_label.lower()
            for it in items:
                if not it.checked_in_at and it.label.strip().lower() == key_lower:
                    it.check_in_after = check_in_iso
                    it.kind = norm_kind
                    if norm_note:
                        it.note = norm_note
                    self._save(items)
                    return it

            item = PersonalDate(
                id=uuid.uuid4().hex[:8],
                date=date_val,
                label=norm_label,
                recurring=False,
                check_in_after=check_in_iso,
                kind=norm_kind,
                note=norm_note,
            )
            items.append(item)
            self._save(items)
            return item

    def due_followups(
        self,
        now: datetime | None = None,
        *,
        window_hours: float = 48.0,
    ) -> list[PersonalDate]:
        """Return unchecked follow-ups whose ``check_in_after`` is due within *window_hours*."""
        cur = _bot_naive_now(now)
        max_age = timedelta(hours=max(1.0, float(window_hours)))
        due: list[tuple[datetime, PersonalDate]] = []
        for it in self._load():
            if not it.check_in_after or it.checked_in_at:
                continue
            dt = _parse_iso_naive(it.check_in_after)
            if dt is None or dt > cur:
                continue
            if (cur - dt) <= max_age:
                due.append((dt, it))
        due.sort(key=lambda pair: pair[0])
        return [it for _, it in due]

    def mark_checked_in(self, date_id: str, now: datetime | None = None) -> bool:
        """Mark a follow-up entry as checked in so it won't re-fire."""
        cur = _bot_naive_now(now)
        with _DATES_LOCK:
            items = self._load()
            for it in items:
                if it.id == date_id:
                    it.checked_in_at = cur.isoformat(timespec="seconds")
                    self._save(items)
                    return True
            return False

    def remove(self, date_id: str) -> bool:
        with _DATES_LOCK:
            items = self._load()
            kept = [i for i in items if i.id != date_id]
            if len(kept) == len(items):
                return False
            self._save(kept)
            return True

    def all(self) -> list[PersonalDate]:
        return self._load()

    def upcoming(
        self,
        days: int = 7,
        today: date | None = None,
        *,
        include_ephemeral: bool = False,
    ) -> list[tuple[int, PersonalDate]]:
        """Dates hitting within the next ``days`` days → [(days_until, item)].

        Recurring entries match yearly on month-day (Feb-29 folds to Feb-28 in
        non-leap years). One-off entries only match their exact date and are
        dropped from consideration once past.
        """
        today = today or timectx.now_in_bot_tz().date()
        out: list[tuple[int, PersonalDate]] = []
        for it in self._load():
            if not include_ephemeral and (
                it.kind in ("ephemeral", "health")
                or (it.kind == "appointment" and bool(it.check_in_after))
            ):
                continue
            try:
                d = datetime.strptime(it.date, "%Y-%m-%d").date()
            except ValueError:
                continue
            if it.recurring:
                m, dd = d.month, d.day
                for year in (today.year, today.year + 1):
                    try:
                        occ = date(year, m, dd)
                    except ValueError:          # Feb 29 → Feb 28
                        occ = date(year, m, dd - 1)
                    delta = (occ - today).days
                    if 0 <= delta <= days:
                        out.append((delta, it))
                        break
            else:
                delta = (d - today).days
                if 0 <= delta <= days:
                    out.append((delta, it))
        out.sort(key=lambda t: t[0])
        return out

    def today_hits(self, today: date | None = None) -> list[PersonalDate]:
        return [it for delta, it in self.upcoming(days=0, today=today) if delta == 0]
