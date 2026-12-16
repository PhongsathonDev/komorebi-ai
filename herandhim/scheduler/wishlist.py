"""
Wishlist — long-running background "things the user said they wanted".

Flow
----
1. The LLM hears "I want to eat sushi soon" / "我下周想去日本"
2. It calls ``wishlist_add(text="去日本吃寿司", urgency="this_week")``
3. The cron-driven ``WishlistTicker`` runs hourly, scores each pending wish
4. When a wish's score exceeds the threshold, it triggers a wish-driven
   proactive message — preempting the normal sentiment-driven proactive
   tick and consuming one of the daily proactive budget slots.

Storage
-------
``~/.herandhim/context/wishlist.json``  — JSON list, simple enough.

Scoring
-------
score = urgency × time_appropriateness × context_match × recency_bonus
  - urgency: low=0.3 / medium=0.6 / high=1.0
  - time_appropriateness: 0.0 during quiet hours, 0.6 mid-day, 1.0 evening
  - context_match: stub for now (always 1.0 — future: weather/location aware)
  - recency_bonus: linearly decays from 1.0 (just added) to 0.3 (60 days old)
    Wishes never expire automatically; user / LLM marks them fulfilled.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any

from .. import config
from ..core import timectx
from ..core.jsonl_utils import atomic_write_json

logger = logging.getLogger(__name__)
_WISHLIST_LOCK = threading.RLock()


URGENCY_WEIGHTS = {"low": 0.3, "medium": 0.6, "high": 1.0}
DEFAULT_TRIGGER_THRESHOLD = 0.55
RECENCY_HALF_LIFE_DAYS = 30   # score halves at 30 days, hits 0.3 floor at ~60d
SURFACE_COOLDOWN_HOURS = 12   # don't re-surface a wish within this window


def _wishlist_path() -> str:
    return os.path.join(str(config.HERANDHIM_HOME), "context", "wishlist.json")


@dataclass
class Wish:
    id: str
    text: str
    urgency: str = "medium"
    status: str = "pending"          # pending | fulfilled | dismissed
    created_at: str = ""
    fulfilled_at: str | None = None
    last_surfaced_at: str | None = None
    surface_count: int = 0
    context: dict[str, Any] = field(default_factory=dict)
    check_in_after: str | None = None
    kind: str = "wish"               # wish | craving | micro_followup

    @classmethod
    def new(
        cls,
        text: str,
        urgency: str = "medium",
        context: dict | None = None,
        *,
        check_in_after: str | None = None,
        kind: str = "wish",
    ) -> "Wish":
        norm_check_in = None
        if check_in_after:
            try:
                dt = datetime.fromisoformat(str(check_in_after).strip())
                if dt.tzinfo is not None:
                    dt = dt.replace(tzinfo=None)
                norm_check_in = dt.isoformat(timespec="seconds")
            except (TypeError, ValueError):
                norm_check_in = None
        norm_kind = kind if kind in ("wish", "craving", "micro_followup") else "wish"
        return cls(
            id=uuid.uuid4().hex[:12],
            text=text.strip(),
            urgency=urgency if urgency in URGENCY_WEIGHTS else "medium",
            created_at=timectx.now_in_bot_tz().replace(tzinfo=None).isoformat(timespec="seconds"),
            context=context or {},
            check_in_after=norm_check_in,
            kind=norm_kind,
        )


_WISH_FIELDS = frozenset(f.name for f in fields(Wish))


class WishlistManager:
    """JSON-backed wishlist with scoring & due-detection helpers."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or _wishlist_path()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    # ── Persistence ──────────────────────────────────────────────────────

    def _load(self) -> list[Wish]:
        with _WISHLIST_LOCK:
            if not os.path.isfile(self.path):
                return []
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                out: list[Wish] = []
                for w in data:
                    if not isinstance(w, dict):
                        continue
                    filtered = {k: v for k, v in w.items() if k in _WISH_FIELDS}
                    if "id" in filtered and "text" in filtered:
                        out.append(Wish(**filtered))
                return out
            except (OSError, json.JSONDecodeError, TypeError) as exc:
                logger.warning("[Wishlist] failed to load %s: %s", self.path, exc)
                return []

    def _save(self, wishes: list[Wish]) -> None:
        with _WISHLIST_LOCK:
            atomic_write_json(self.path, [asdict(w) for w in wishes], trailing_newline=False)

    # ── CRUD ─────────────────────────────────────────────────────────────

    def add(
        self,
        text: str,
        urgency: str = "medium",
        context: dict | None = None,
        *,
        check_in_after: str | None = None,
        kind: str = "wish",
    ) -> Wish:
        with _WISHLIST_LOCK:
            wishes = self._load()
            norm_text = text.strip()
            norm_check_in: str | None = None
            if check_in_after:
                try:
                    dt = datetime.fromisoformat(str(check_in_after).strip())
                    if dt.tzinfo is not None:
                        dt = dt.replace(tzinfo=None)
                    norm_check_in = dt.isoformat(timespec="seconds")
                except (TypeError, ValueError):
                    norm_check_in = None
            # Dedupe by normalized text in pending set
            for w in wishes:
                if w.status == "pending" and w.text.strip().lower() == norm_text.lower():
                    changed = False
                    if norm_check_in and not w.check_in_after:
                        w.check_in_after = norm_check_in
                        changed = True
                    if kind in ("craving", "micro_followup") and w.kind == "wish":
                        w.kind = kind
                        changed = True
                    if changed:
                        self._save(wishes)
                    return w
            wish = Wish.new(
                norm_text,
                urgency,
                context,
                check_in_after=norm_check_in,
                kind=kind,
            )
            wishes.append(wish)
            self._save(wishes)
            logger.info("[Wishlist] added '%s' (id=%s urgency=%s)", text[:50], wish.id, urgency)
            return wish

    def mark_fulfilled(self, wish_id: str) -> bool:
        with _WISHLIST_LOCK:
            wishes = self._load()
            for w in wishes:
                if w.id == wish_id and w.status == "pending":
                    w.status = "fulfilled"
                    w.fulfilled_at = timectx.now_in_bot_tz().replace(tzinfo=None).isoformat(timespec="seconds")
                    self._save(wishes)
                    return True
            return False

    def dismiss(self, wish_id: str) -> bool:
        with _WISHLIST_LOCK:
            wishes = self._load()
            for w in wishes:
                if w.id == wish_id and w.status == "pending":
                    w.status = "dismissed"
                    self._save(wishes)
                    return True
            return False

    def list_pending(self) -> list[Wish]:
        return [w for w in self._load() if w.status == "pending"]

    def mark_surfaced(self, wish_id: str) -> None:
        with _WISHLIST_LOCK:
            wishes = self._load()
            for w in wishes:
                if w.id == wish_id:
                    w.last_surfaced_at = timectx.now_in_bot_tz().replace(tzinfo=None).isoformat(timespec="seconds")
                    w.surface_count += 1
                    self._save(wishes)
                    return

    # ── Scoring ──────────────────────────────────────────────────────────

    @staticmethod
    def _recency_score(created_at: str) -> float:
        try:
            created = datetime.fromisoformat(created_at)
        except (ValueError, TypeError):
            return 0.5
        days_old = max(0.0, (timectx.now_in_bot_tz().replace(tzinfo=None) - created).total_seconds() / 86400)
        # Exponential decay with floor at 0.3
        decay = 0.5 ** (days_old / RECENCY_HALF_LIFE_DAYS)
        return max(0.3, decay)

    @staticmethod
    def _time_appropriateness(now: datetime) -> float:
        """Quiet hours → 0, mid-day → 0.6, after-work / evening → 1.0."""
        h = now.hour
        if h < 8 or h >= 23:
            return 0.0  # quiet
        if 8 <= h < 12:
            return 0.5  # morning, casual time
        if 12 <= h < 18:
            return 0.7  # midday / afternoon, OK
        return 1.0      # 18-23, evening, prime nudge time

    def score(self, wish: Wish, now: datetime | None = None) -> float:
        now = now or timectx.now_in_bot_tz()
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)

        # Scheduled micro-followup check-in gate
        followup_due = False
        if wish.check_in_after:
            try:
                due_dt = datetime.fromisoformat(wish.check_in_after)
                if due_dt.tzinfo is not None:
                    due_dt = due_dt.replace(tzinfo=None)
                if now < due_dt:
                    return 0.0
                followup_due = True
            except (ValueError, TypeError):
                pass

        # Cool-down check
        if wish.last_surfaced_at:
            try:
                last = datetime.fromisoformat(wish.last_surfaced_at)
                if last.tzinfo is not None:
                    last = last.replace(tzinfo=None)
                if (now - last) < timedelta(hours=SURFACE_COOLDOWN_HOURS):
                    return 0.0
            except ValueError:
                pass

        urgency = URGENCY_WEIGHTS.get(wish.urgency, 0.5)
        time_factor = self._time_appropriateness(now)
        recency = self._recency_score(wish.created_at)
        context_match = 1.0  # placeholder for future weather/loc match
        base_score = urgency * time_factor * context_match * recency
        if followup_due and time_factor > 0.0:
            if time_factor >= 0.5:
                return min(1.0, max(base_score, 0.72))
            return max(base_score, 0.72 * time_factor)
        return base_score

    def due_followups(self, now: datetime | None = None, *, max_surfaces: int = 3) -> list[Wish]:
        """Return pending follow-up/craving wishes whose ``check_in_after`` is due."""
        cur = now or timectx.now_in_bot_tz()
        if cur.tzinfo is not None:
            cur = cur.replace(tzinfo=None)
        due: list[tuple[datetime, Wish]] = []
        for w in self.list_pending():
            if not w.check_in_after or w.surface_count >= max_surfaces:
                continue
            try:
                due_dt = datetime.fromisoformat(w.check_in_after)
                if due_dt.tzinfo is not None:
                    due_dt = due_dt.replace(tzinfo=None)
            except (ValueError, TypeError):
                continue
            if cur < due_dt:
                continue
            if w.last_surfaced_at:
                try:
                    last = datetime.fromisoformat(w.last_surfaced_at)
                    if last.tzinfo is not None:
                        last = last.replace(tzinfo=None)
                    if (cur - last) < timedelta(hours=SURFACE_COOLDOWN_HOURS):
                        continue
                except ValueError:
                    pass
            due.append((due_dt, w))
        due.sort(key=lambda pair: pair[0])
        return [w for _, w in due]

    def due_now(self, now: datetime | None = None,
                threshold: float = DEFAULT_TRIGGER_THRESHOLD) -> list[tuple[Wish, float]]:
        """Return (wish, score) pairs whose score is at/above threshold,
        highest-scored first."""
        now = now or timectx.now_in_bot_tz()
        ranked = [
            (w, self.score(w, now))
            for w in self.list_pending()
        ]
        ranked = [(w, s) for w, s in ranked if s >= threshold]
        ranked.sort(key=lambda ws: ws[1], reverse=True)
        return ranked
