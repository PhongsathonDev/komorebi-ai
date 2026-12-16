"""Proactive state, unanswered ledger, and persisted UserPresence analytics (6.3).

Maintains:
  1. In-process fast ledger (``record_sent``, ``unanswered``, ``clear``) for
     backward compatibility with existing reply-time checks.
  2. Persisted ``UserPresenceStore`` (``context/proactive_presence.json``):
     - 30-day rolling user activity timestamps -> 24-hour activity histogram
       & ``likely_active(session_id, hour)`` (returns True during cold start < 10 samples)
     - Rolling response latencies (proactive sent -> user reply) -> ``response_lag_p50``
     - Persisted ``ignore_streak`` & ``effective_min_gap_minutes`` exponential backoff
     - Rolling 24h proactive send timestamps -> ``sent_in_last_24h`` & ``seconds_since_last_sent``
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from .. import config
from . import timectx

_lock = threading.Lock()
_unanswered: dict[str, int] = {}
_presence_lock = threading.Lock()

_COLD_START_MIN_SAMPLES = 10
_MAX_TIMESTAMPS_PER_SESSION = 600
_MAX_RESPONSE_LAGS = 50
_MAX_PROACTIVE_TS = 100
_RETENTION_DAYS = 30


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _parse_iso(ts_str: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts_str))
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except (TypeError, ValueError):
        return None


def _to_naive_bot_dt(now: datetime | None = None) -> datetime:
    dt = now or timectx.now_in_bot_tz()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


class UserPresenceStore:
    """Persisted per-session user presence, response latency, and ignore-streak backoff."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return config.HERANDHIM_HOME / "context" / "proactive_presence.json"

    def _load_unlocked(self) -> dict[str, Any]:
        p = self.path
        if not p.is_file():
            return {"sessions": {}}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                return data
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return {"sessions": {}}

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        _atomic_write_json(self.path, data)

    @staticmethod
    def _ensure_session(data: dict[str, Any], session_id: str) -> dict[str, Any]:
        sessions = data.setdefault("sessions", {})
        rec = sessions.get(session_id)
        if not isinstance(rec, dict):
            rec = {}
            sessions[session_id] = rec
        rec.setdefault("user_timestamps", [])
        rec.setdefault("proactive_timestamps", [])
        rec.setdefault("response_lags_sec", [])
        rec.setdefault("ignore_streak", 0)
        rec.setdefault("last_proactive_at", "")
        rec.setdefault("last_user_at", "")
        return rec

    @staticmethod
    def _prune_30d(ts_list: list[str], now_naive: datetime) -> list[str]:
        cutoff = now_naive - timedelta(days=_RETENTION_DAYS)
        kept: list[str] = []
        for s in ts_list:
            dt = _parse_iso(s)
            if dt is not None and dt >= cutoff:
                kept.append(dt.isoformat(timespec="seconds"))
        return kept[-_MAX_TIMESTAMPS_PER_SESSION:]

    def record_user_activity(self, session_id: str, now: datetime | None = None) -> None:
        """Record an inbound user message: updates 30d histogram, latency p50, and resets ignore_streak."""
        cur = _to_naive_bot_dt(now)
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = self._ensure_session(data, sid)
            ts_list = self._prune_30d(list(rec.get("user_timestamps") or []), cur)
            ts_list.append(cur.isoformat(timespec="seconds"))
            rec["user_timestamps"] = ts_list[-_MAX_TIMESTAMPS_PER_SESSION:]
            rec["last_user_at"] = cur.isoformat(timespec="seconds")

            # If there was a pending proactive send, measure response latency once
            if int(rec.get("ignore_streak") or 0) > 0 and rec.get("last_proactive_at"):
                last_pro = _parse_iso(rec["last_proactive_at"])
                if last_pro is not None:
                    lag = (cur - last_pro).total_seconds()
                    if 0 <= lag <= 48 * 3600:
                        lags = list(rec.get("response_lags_sec") or [])
                        lags.append(round(lag, 1))
                        rec["response_lags_sec"] = lags[-_MAX_RESPONSE_LAGS:]

            rec["ignore_streak"] = 0
            self._save_unlocked(data)

    def record_proactive_sent(self, session_id: str, now: datetime | None = None) -> int:
        """Record an outbound proactive send and increment persisted ignore_streak."""
        cur = _to_naive_bot_dt(now)
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = self._ensure_session(data, sid)
            pro_list = self._prune_30d(list(rec.get("proactive_timestamps") or []), cur)
            iso = cur.isoformat(timespec="seconds")
            pro_list.append(iso)
            rec["proactive_timestamps"] = pro_list[-_MAX_PROACTIVE_TS:]
            rec["last_proactive_at"] = iso
            streak = int(rec.get("ignore_streak") or 0) + 1
            rec["ignore_streak"] = streak
            self._save_unlocked(data)
            return streak

    def get_ignore_streak(self, session_id: str) -> int:
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = data.get("sessions", {}).get(sid) or {}
            return max(0, int(rec.get("ignore_streak") or 0))

    def hourly_histogram(self, session_id: str, now: datetime | None = None) -> list[int]:
        """Return 24-bin hourly counts of user messages over the last 30 days."""
        cur = _to_naive_bot_dt(now)
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = data.get("sessions", {}).get(sid) or {}
            raw = list(rec.get("user_timestamps") or [])
        pruned = self._prune_30d(raw, cur)
        bins = [0] * 24
        for s in pruned:
            dt = _parse_iso(s)
            if dt is not None:
                bins[dt.hour] += 1
        return bins

    def likely_active(self, session_id: str, hour: int, now: datetime | None = None) -> bool:
        """True if user is historically active around *hour* (±1h window), or during cold start."""
        bins = self.hourly_histogram(session_id, now=now)
        total = sum(bins)
        if total < _COLD_START_MIN_SAMPLES:
            return True
        h = int(hour) % 24
        window_hits = bins[(h - 1) % 24] + bins[h] + bins[(h + 1) % 24]
        # Uniform share for a 3-hour window is 3/24 = 12.5%; allow if >= 4% of traffic or >= 2 hits
        return window_hits >= 2 and (window_hits / total) >= 0.04

    def response_lag_p50(self, session_id: str) -> float | None:
        """Median response latency in seconds, or None if no replies recorded yet."""
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = data.get("sessions", {}).get(sid) or {}
            lags = [float(x) for x in (rec.get("response_lags_sec") or []) if isinstance(x, (int, float))]
        if not lags:
            return None
        return float(median(lags))

    def sent_in_last_24h(self, session_id: str, now: datetime | None = None) -> int:
        cur = _to_naive_bot_dt(now)
        cutoff = cur - timedelta(hours=24)
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = data.get("sessions", {}).get(sid) or {}
            raw = list(rec.get("proactive_timestamps") or [])
        count = 0
        for s in raw:
            dt = _parse_iso(s)
            if dt is not None and cutoff <= dt <= cur + timedelta(seconds=5):
                count += 1
        return count

    def seconds_since_last_sent(self, session_id: str, now: datetime | None = None) -> float | None:
        cur = _to_naive_bot_dt(now)
        sid = session_id or "default"
        with _presence_lock:
            data = self._load_unlocked()
            rec = data.get("sessions", {}).get(sid) or {}
            raw_last = rec.get("last_proactive_at")
        if not raw_last:
            return None
        dt = _parse_iso(str(raw_last))
        if dt is None:
            return None
        return max(0.0, (cur - dt).total_seconds())

    def effective_min_gap_minutes(
        self,
        session_id: str,
        *,
        base_min_gap: float = 90.0,
        max_gap_minutes: float = 720.0,
    ) -> float:
        """Scale minimum gap exponentially as ``ignore_streak`` increases."""
        streak = self.get_ignore_streak(session_id)
        if streak <= 0:
            return float(base_min_gap)
        scaled = float(base_min_gap) * (2 ** min(streak, 4))
        return min(float(max_gap_minutes), scaled)

    def get_summary(self, session_id: str, now: datetime | None = None) -> dict[str, Any]:
        cur = _to_naive_bot_dt(now)
        bins = self.hourly_histogram(session_id, now=cur)
        return {
            "session_id": session_id,
            "ignore_streak": self.get_ignore_streak(session_id),
            "likely_active_now": self.likely_active(session_id, cur.hour, now=cur),
            "response_lag_p50_sec": self.response_lag_p50(session_id),
            "sent_last_24h": self.sent_in_last_24h(session_id, now=cur),
            "effective_min_gap_min": self.effective_min_gap_minutes(session_id),
            "sample_count": sum(bins),
        }


_default_store = UserPresenceStore()


def get_presence_store() -> UserPresenceStore:
    """Return the default UserPresenceStore (dynamically bound to HERANDHIM_HOME)."""
    return _default_store


def record_sent(session_id: str, now: datetime | None = None) -> int:
    """Count one proactive message as sent-and-not-yet-answered (in-memory + presence store)."""
    with _lock:
        n = _unanswered.get(session_id, 0) + 1
        _unanswered[session_id] = n
    try:
        _default_store.record_proactive_sent(session_id, now=now)
    except Exception:
        pass
    return n


def unanswered(session_id: str) -> int:
    """How many proactive messages are still unanswered in this session (in-process ledger)."""
    with _lock:
        return _unanswered.get(session_id, 0)


def clear(session_id: str) -> None:
    """The user said something — the streak is over."""
    with _lock:
        _unanswered.pop(session_id, None)


def record_user_activity(session_id: str, now: datetime | None = None) -> None:
    """Record inbound user activity in the persisted UserPresenceStore."""
    try:
        _default_store.record_user_activity(session_id, now=now)
    except Exception:
        pass


__all__ = [
    "UserPresenceStore",
    "clear",
    "get_presence_store",
    "record_sent",
    "record_user_activity",
    "unanswered",
]
