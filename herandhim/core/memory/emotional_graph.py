"""
Emotional Graph — sentiment analysis, emotion timeline, and relationship state.

Components
----------
- SentimentAnalyzer   — LLM-side-effect sentiment/topic extraction
- EmotionalGraph      — time-series emotion memory (JSONL-backed)
- RelationshipStore   — relationship dimensions (temperature, trust, intimacy, understanding)

All data is persisted under ``~/.herandhim/context/affect/``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from ..jsonl_utils import (
    append_jsonl,
    atomic_write_json,
    count_jsonl_lines,
    file_signature,
    get_path_lock,
    read_jsonl,
    rewrite_jsonl_atomic,
)

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

_DEFAULT_AFFECT_DIR = "affect"

# EmotionalGraph pruning thresholds
MAX_DAYS_KEEP = 90           # Events older than this are pruned
MAX_EVENTS_KEEP = 10000      # Maximum events kept in file
PRUNE_CHECK_INTERVAL = 1000  # Check pruning every N writes

_SENTIMENT_SYSTEM_PROMPT = """\
You are an emotion-analysis sidecar. Given the user message and assistant response,
extract structured emotional metadata in JSON only. No explanation.

Return:
{
  "sentiment": "positive" | "negative" | "neutral",
  "intensity": 0.0-1.0,
  "topic": "short topic label",
  "summary": "one-sentence event summary",
  "follow_up": true | false
}

Rules:
- sentiment: the user's emotional tone
- intensity: how strong the emotion is (0=flat, 1=extreme)
- topic: 1-3 word topic (e.g. "work stress", "hobby sharing", "greeting")
- summary: max 15 words describing the key event or feeling
- follow_up: true if the conversation ended with an unresolved thread or question
"""


# ── SentimentAnalyzer ─────────────────────────────────────────────────────────

class SentimentAnalyzer:
    """Extract emotional metadata from conversation using LLM side-effect."""

    SYSTEM_PROMPT = _SENTIMENT_SYSTEM_PROMPT

    @staticmethod
    def parse(raw: str) -> dict[str, Any]:
        """Parse JSON from LLM output, with fallback to neutral defaults."""
        # Strip markdown code fences if present
        text = raw.strip()
        if text.startswith("```"):
            # Find the first { and last }
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                text = text[start : end + 1]
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            logger.debug("Failed to parse sentiment JSON: %s", raw[:200])
            return {
                "sentiment": "neutral",
                "intensity": 0.0,
                "topic": "general",
                "summary": "",
                "follow_up": False,
            }
        # Normalise + validate
        sentiment = data.get("sentiment", "neutral")
        if sentiment not in ("positive", "negative", "neutral"):
            sentiment = "neutral"
        intensity = float(data.get("intensity", 0.0))
        intensity = max(0.0, min(1.0, intensity))
        return {
            "sentiment": sentiment,
            "intensity": intensity,
            "topic": str(data.get("topic", "general"))[:50],
            "summary": str(data.get("summary", ""))[:120],
            "follow_up": bool(data.get("follow_up", False)),
        }


# ── EmotionalGraph ────────────────────────────────────────────────────────────

class EmotionalGraph:
    """Time-series emotional memory backed by a JSONL file.

    Each event is stored as one JSON line:
      {ts, topic, sentiment, intensity, context_summary}
    """

    def __init__(self, affect_dir: str | None = None) -> None:
        if affect_dir is None:
            from ... import config as _cfg
            affect_dir = os.path.join(
                str(_cfg.HERANDHIM_HOME), "context", _DEFAULT_AFFECT_DIR,
            )
        self._affect_dir = affect_dir
        os.makedirs(self._affect_dir, exist_ok=True)
        self._path = os.path.join(self._affect_dir, "emotional_graph.jsonl")
        self._write_counter = 0  # tracks writes since last prune check
        self._event_count = self._count_lines()
        self._lock = threading.RLock()

    # ── Persistence ───────────────────────────────────────────────────────────

    def _read_all(self) -> list[dict]:
        """Read all events from the JSONL file (oldest first).

        Corrupt lines are skipped with a warning via ``jsonl_utils.read_jsonl``.
        """
        with self._lock:
            return read_jsonl(self._path, skip_corrupt=True)

    def _atomic_append(self, event: dict) -> None:
        """Atomically append one event to the JSONL file."""
        if not append_jsonl(self._path, event):
            logger.warning("Failed to write emotional_graph event to %s", self._path)

    def _count_lines(self) -> int:
        """Fast count of lines in the JSONL file (does not parse JSON)."""
        return count_jsonl_lines(self._path)

    def _prune_old_events(self, before_days: int = MAX_DAYS_KEEP) -> None:
        """Delete events older than *before_days* days and trim to MAX_EVENTS_KEEP."""
        if not os.path.isfile(self._path):
            return
        cutoff = (datetime.now() - timedelta(days=before_days)).isoformat(timespec="seconds")
        events = read_jsonl(self._path, skip_corrupt=True)
        events_to_keep = [ev for ev in events if ev.get("ts", "") >= cutoff]

        if len(events_to_keep) > MAX_EVENTS_KEEP:
            events_to_keep = events_to_keep[-MAX_EVENTS_KEEP:]

        if len(events_to_keep) == self._event_count:
            self._write_counter = 0
            return

        if rewrite_jsonl_atomic(self._path, events_to_keep):
            self._event_count = len(events_to_keep)
            self._write_counter = 0
            logger.info(
                "[EmotionalGraph] Pruned to %d events (keeping last %d days).",
                self._event_count, before_days,
            )

    # ── Public API ────────────────────────────────────────────────────────────

    def add_event(
        self,
        topic: str,
        sentiment: str,
        intensity: float,
        context_summary: str = "",
    ) -> None:
        """Record one emotional event with the current timestamp."""
        with self._lock:
            event = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "topic": topic,
                "sentiment": sentiment,
                "intensity": round(intensity, 3),
                "context_summary": context_summary,
            }
            self._atomic_append(event)
            self._event_count += 1
            self._write_counter += 1
            # Periodic pruning check
            if self._write_counter >= PRUNE_CHECK_INTERVAL:
                self._prune_old_events()

    def get_recent(self, days: int = 7) -> list[dict]:
        """Return events from the last *days* days."""
        cutoff = datetime.now() - timedelta(days=days)
        cutoff_str = cutoff.isoformat()
        return [
            e for e in self._read_all()
            if e.get("ts", "") >= cutoff_str
        ]

    def get_topic_sentiment(self, topic: str) -> dict[str, Any]:
        """Return aggregate sentiment stats for a topic.

        Scans at most MAX_EVENTS_KEEP events (which covers up to
        MAX_DAYS_KEEP days of history after pruning).
        """
        all_events = self._read_all()
        matching = [e for e in all_events if e.get("topic", "").lower() == topic.lower()]
        if not matching:
            return {"topic": topic, "count": 0, "avg_sentiment": "neutral", "avg_intensity": 0.0}

        sentiment_scores = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}
        scores = [sentiment_scores.get(e.get("sentiment", "neutral"), 0.0) * e.get("intensity", 0.5) for e in matching]
        avg_score = sum(scores) / len(scores)
        avg_intensity = sum(e.get("intensity", 0.5) for e in matching) / len(matching)

        # Map avg_score back to a label
        if avg_score > 0.2:
            avg_sent = "positive"
        elif avg_score < -0.2:
            avg_sent = "negative"
        else:
            avg_sent = "neutral"

        return {
            "topic": topic,
            "count": len(matching),
            "avg_sentiment": avg_sent,
            "avg_intensity": round(avg_intensity, 3),
        }

    def get_trend(self) -> list[dict]:
        """Return daily aggregate sentiment for the last 14 days.

        Each entry: {date, avg_sentiment, avg_intensity, event_count}
        """
        all_events = self._read_all()
        sentiment_scores = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}

        daily: dict[str, list[float]] = defaultdict(list)
        daily_intensity: dict[str, list[float]] = defaultdict(list)

        for e in all_events:
            ts = e.get("ts", "")
            day = ts[:10] if len(ts) >= 10 else "unknown"
            score = sentiment_scores.get(e.get("sentiment", "neutral"), 0.0) * e.get("intensity", 0.5)
            daily[day].append(score)
            daily_intensity[day].append(e.get("intensity", 0.5))

        # Build trend for last 14 days
        trend: list[dict] = []
        for i in range(13, -1, -1):
            day = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
            scores = daily.get(day, [])
            if scores:
                avg = sum(scores) / len(scores)
                avg_int = sum(daily_intensity.get(day, [0.5])) / len(daily_intensity.get(day, [0.5]))
                if avg > 0.2:
                    label = "positive"
                elif avg < -0.2:
                    label = "negative"
                else:
                    label = "neutral"
                trend.append({
                    "date": day,
                    "avg_sentiment": label,
                    "avg_intensity": round(avg_int, 3),
                    "event_count": len(scores),
                })
            else:
                trend.append({
                    "date": day,
                    "avg_sentiment": "neutral",
                    "avg_intensity": 0.0,
                    "event_count": 0,
                })
        return trend

    def get_summary(self, max_events: int = 5) -> str:
        """Return a human-readable summary of recent emotional state."""
        recent = self.get_recent(days=7)
        if not recent:
            return "No recent emotional data."

        # Calculate overall sentiment
        sentiment_scores = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}
        scores = [sentiment_scores.get(e.get("sentiment", "neutral"), 0.0) * e.get("intensity", 0.5) for e in recent]
        avg_score = sum(scores) / len(scores) if scores else 0.0

        if avg_score > 0.2:
            overall = "positive 😊"
        elif avg_score < -0.2:
            overall = "negative 😔"
        else:
            overall = "neutral 😐"

        # Top topics
        topics = defaultdict(list)
        for e in recent:
            topics[e.get("topic", "general")].append(e)
        top_topics = sorted(topics.items(), key=lambda x: len(x[1]), reverse=True)[:3]

        lines = [
            f"Recent mood (7 days): {overall}",
            f"Events recorded: {len(recent)}",
        ]
        if top_topics:
            lines.append("Topics:")
            for topic, evts in top_topics:
                sents = [e.get("sentiment", "neutral") for e in evts]
                sent_summary = f"{sents.count('positive')}👍 {sents.count('negative')}👎 {sents.count('neutral')}➖"
                lines.append(f"  - {topic}: {sent_summary}")

        return "\n".join(lines)


# ── RelationshipStore ─────────────────────────────────────────────────────────

PACING_RULES: dict[str, dict[str, float | int]] = {
    "fast": {"daily_cap": 16.0, "min_active_days": 2},
    "balanced": {"daily_cap": 6.5, "min_active_days": 5},
    "slow_burn": {"daily_cap": 3.2, "min_active_days": 12},
}

RELATIONSHIP_STAGES: tuple[str, ...] = (
    "just_met",
    "getting_close",
    "dating",
    "deeply_bonded",
)


class RelationshipStore:
    """Maintains 4-stage hybrid relationship progression and emotional dimensions.

    Dimensions (0-100):
      - relationship_temperature : warmth / affection
      - trust                    : safety & emotional openness
      - intimacy                 : closeness & flirtatious comfort
      - understanding            : how well you know each other

    Hybrid progression axes:
      1. Conversation quality & emotional target (external venting builds trust;
         direct hostility/conflict toward the companion reduces scores).
      2. Active chat days + daily gain cap (prevents 10-minute speedruns and
         never decays on silence).
      3. Milestone Gate: ``getting_close`` -> ``dating`` requires mutual
         confirmation (or starting in ``dating`` mode).
    """

    DIMENSIONS = ("relationship_temperature", "trust", "intimacy", "understanding")

    def __init__(
        self,
        affect_dir: str | None = None,
        *,
        start_mode: str | None = None,
    ) -> None:
        if affect_dir is None:
            from ... import config as _cfg
            affect_dir = os.path.join(
                str(_cfg.HERANDHIM_HOME), "context", _DEFAULT_AFFECT_DIR,
            )
        self._affect_dir = affect_dir
        os.makedirs(self._affect_dir, exist_ok=True)
        self._path = os.path.join(self._affect_dir, "relationship.json")
        self._data: dict[str, float] = {}
        self._start_mode: str = self._resolve_start_mode(start_mode)
        self._dating_confirmed: bool = self._start_mode == "dating"
        self._anniversary_date: str | None = None
        self._active_days: list[str] = []
        self._daily_gain_date: str = ""
        self._daily_gain_used: float = 0.0
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._load()

    @staticmethod
    def _resolve_start_mode(start_mode: str | None = None) -> str:
        if start_mode in ("just_met", "dating"):
            return start_mode
        try:
            from ... import config as _cfg
            return _cfg.relationship_start_mode()
        except Exception:
            return "just_met"

    @staticmethod
    def _resolve_pacing(pacing: str | None = None) -> str:
        if pacing in PACING_RULES:
            return pacing
        try:
            from ... import config as _cfg
            return _cfg.relationship_pacing()
        except Exception:
            return "balanced"

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            self._reset(self._start_mode)
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("invalid relationship.json")
            base_val = 55.0 if data.get("start_mode") == "dating" else 12.0
            self._data = {
                k: max(0.0, min(100.0, float(data.get(k, base_val))))
                for k in self.DIMENSIONS
            }
            sm = data.get("start_mode")
            if sm in ("just_met", "dating"):
                self._start_mode = sm
            elif "dating_confirmed" not in data and self._closeness_unlocked() >= 50.0:
                # Backward-compat for legacy installs already at >= 50
                self._dating_confirmed = True
            if "dating_confirmed" in data:
                self._dating_confirmed = bool(data.get("dating_confirmed"))
            elif self._start_mode == "dating":
                self._dating_confirmed = True
            self._anniversary_date = data.get("anniversary_date") or None
            raw_days = data.get("active_days") or []
            self._active_days = sorted({str(d) for d in raw_days if str(d).strip()})
            self._daily_gain_date = str(data.get("daily_gain_date") or "")
            self._daily_gain_used = max(0.0, float(data.get("daily_gain_used", 0.0)))
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._reset(self._start_mode)
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save(self) -> None:
        """Atomic write via temporary file."""
        payload: dict[str, Any] = {
            **self._data,
            "start_mode": self._start_mode,
            "dating_confirmed": self._dating_confirmed,
            "anniversary_date": self._anniversary_date,
            "active_days": self._active_days,
            "daily_gain_date": self._daily_gain_date,
            "daily_gain_used": round(self._daily_gain_used, 3),
        }
        atomic_write_json(self._path, payload, trailing_newline=False)
        self._loaded_sig = file_signature(self._path)

    def _reset(self, start_mode: str | None = None) -> None:
        mode = self._resolve_start_mode(start_mode)
        self._start_mode = mode
        if mode == "dating":
            self._data = {dim: 55.0 for dim in self.DIMENSIONS}
            self._dating_confirmed = True
            self._anniversary_date = datetime.now().date().isoformat()
        else:
            self._data = {dim: 12.0 for dim in self.DIMENSIONS}
            self._dating_confirmed = False
            self._anniversary_date = None
        self._active_days = []
        self._daily_gain_date = ""
        self._daily_gain_used = 0.0

    def reset_for_start_mode(self, start_mode: str) -> None:
        """Re-initialize dimensions and gate for a newly chosen start mode."""
        with self._lock:
            self._sync_from_disk_locked()
            self._reset(start_mode)
            self._save()

    # ── Progression & Stage Queries ───────────────────────────────────────────

    def _closeness_unlocked(self) -> float:
        if not self._data:
            return 12.0
        return sum(self._data.get(d, 12.0) for d in self.DIMENSIONS) / len(self.DIMENSIONS)

    def get_closeness(self) -> float:
        """Return overall closeness score (0-100)."""
        with self._lock:
            self._sync_from_disk_locked()
            return self._closeness_unlocked()

    def get_stage(self) -> str:
        """Return one of: 'just_met', 'getting_close', 'dating', 'deeply_bonded'."""
        with self._lock:
            self._sync_from_disk_locked()
            score = self.get_closeness()
            if score < 25.0:
                return "just_met"
            if score < 50.0 or not self._dating_confirmed:
                return "getting_close"
            if score < 75.0:
                return "dating"
            return "deeply_bonded"

    def can_accept_confession(self, pacing: str | None = None) -> bool:
        """True if the Milestone Gate allows moving from getting_close -> dating."""
        with self._lock:
            self._sync_from_disk_locked()
            if self._dating_confirmed:
                return True
            rule = PACING_RULES[self._resolve_pacing(pacing)]
            min_days = int(rule["min_active_days"])
            return self.get_closeness() >= 38.0 and len(self._active_days) >= min_days

    def confirm_dating(self, anniversary_date: str | None = None) -> bool:
        """Unlock the Milestone Gate into 'dating' and record anniversary."""
        with self._lock:
            self._sync_from_disk_locked()
            already = self._dating_confirmed
            self._dating_confirmed = True
            if not self._anniversary_date:
                self._anniversary_date = anniversary_date or datetime.now().date().isoformat()
            for dim in self.DIMENSIONS:
                if self._data.get(dim, 12.0) < 52.0:
                    self._data[dim] = 52.0
            self._save()
            return not already

    def get_progression_state(self) -> dict[str, Any]:
        """Return full progression metadata for prompts, UI, and diagnostics."""
        with self._lock:
            self._sync_from_disk_locked()
            pacing = self._resolve_pacing()
            rule = PACING_RULES[pacing]
            return {
                "stage": self.get_stage(),
                "closeness": round(self.get_closeness(), 2),
                "start_mode": self._start_mode,
                "pacing": pacing,
                "dating_confirmed": self._dating_confirmed,
                "anniversary_date": self._anniversary_date,
                "active_days": list(self._active_days),
                "active_day_count": len(self._active_days),
                "min_active_days": int(rule["min_active_days"]),
                "daily_gain_used": round(self._daily_gain_used, 2),
                "daily_gain_cap": float(rule["daily_cap"]),
                "can_accept_confession": self.can_accept_confession(pacing),
            }

    # ── Public API ────────────────────────────────────────────────────────────

    def update_from_sentiment(
        self,
        sentiment: str,
        intensity: float,
        *,
        target: str = "external",
        today: str | None = None,
        pacing: str | None = None,
    ) -> dict[str, Any]:
        """Update relationship dimensions using hybrid 3-axis rules.

        4.2 target distinction:
          - Negative + external venting -> user trusts you with vulnerability:
            INCREASES trust, intimacy, understanding (within daily cap).
          - Negative + companion target -> real hurt/conflict:
            DECREASES relationship_temperature, trust, intimacy, understanding.
        4.3 hybrid gates:
          - Positive / external-negative / neutral gains are capped per active day.
          - While ``dating_confirmed`` is False, dimensions stay capped below 49.5
            (Milestone Gate holds at ``getting_close`` until mutual confirmation).
        """
        with self._lock:
            self._sync_from_disk_locked()
            today_str = today or datetime.now().date().isoformat()
            if today_str not in self._active_days:
                self._active_days.append(today_str)
                self._active_days.sort()
            if self._daily_gain_date != today_str:
                self._daily_gain_date = today_str
                self._daily_gain_used = 0.0

            rule = PACING_RULES[self._resolve_pacing(pacing)]
            daily_cap = float(rule["daily_cap"])
            remaining_cap = max(0.0, daily_cap - self._daily_gain_used)
            clamped_intensity = max(0.0, min(1.0, float(intensity)))
            norm_target = (target or "external").lower()

            deltas: dict[str, float] = {d: 0.0 for d in self.DIMENSIONS}
            if sentiment == "negative" and norm_target in ("companion", "relationship"):
                # Direct hurt/conflict toward the companion reduces closeness
                base = -clamped_intensity * 3.0
                deltas = {
                    "relationship_temperature": base * 1.0,
                    "trust": base * 0.8,
                    "intimacy": base * 0.6,
                    "understanding": base * 0.3,
                }
            elif sentiment == "negative":
                # 4.2: Opening up about external stress/sadness builds trust & intimacy
                deltas = {
                    "relationship_temperature": clamped_intensity * 0.6,
                    "trust": clamped_intensity * 2.2,
                    "intimacy": clamped_intensity * 1.6,
                    "understanding": clamped_intensity * 1.4,
                }
            elif sentiment == "positive":
                base = clamped_intensity * 3.0
                deltas = {
                    "relationship_temperature": base * 1.0,
                    "trust": base * 0.7,
                    "intimacy": base * 0.8,
                    "understanding": base * 0.7,
                }
            else:
                # Neutral quality engagement gives a tiny familiarity bump (never decays)
                deltas = {d: 0.3 for d in self.DIMENSIONS}

            # Apply daily gain cap to positive deltas
            avg_pos_delta = sum(max(0.0, v) for v in deltas.values()) / len(self.DIMENSIONS)
            if avg_pos_delta > 0:
                if remaining_cap <= 0:
                    scale = 0.0
                elif avg_pos_delta > remaining_cap:
                    scale = remaining_cap / avg_pos_delta
                else:
                    scale = 1.0
                for d in self.DIMENSIONS:
                    if deltas[d] > 0:
                        deltas[d] *= scale
                self._daily_gain_used += min(avg_pos_delta, remaining_cap)

            ceiling = 100.0 if self._dating_confirmed else 49.5
            for dim in self.DIMENSIONS:
                nxt = self._data.get(dim, 12.0) + deltas[dim]
                self._data[dim] = max(0.0, min(ceiling, nxt))

            self._save()
            return self.get_progression_state()

    def apply_repair_bonus(
        self,
        trust_delta: float = 2.5,
        understanding_delta: float = 2.5,
    ) -> dict[str, Any]:
        """Reward genuine conflict repair with trust & understanding growth (5.2)."""
        with self._lock:
            self._sync_from_disk_locked()
            ceiling = 100.0 if self._dating_confirmed else 49.5
            self._data["trust"] = max(
                0.0,
                min(ceiling, self._data.get("trust", 12.0) + max(0.0, float(trust_delta))),
            )
            self._data["understanding"] = max(
                0.0,
                min(ceiling, self._data.get("understanding", 12.0) + max(0.0, float(understanding_delta))),
            )
            self._save()
            return self.get_progression_state()

    def get_summary(self) -> str:
        """Return human-readable relationship summary."""
        from .. import lang as _lang
        parts = []
        if _lang.is_chinese():
            labels = {
                "relationship_temperature": "温度",
                "trust": "信任",
                "intimacy": "亲密",
                "understanding": "理解",
            }
        elif _lang.is_thai():
            labels = {
                "relationship_temperature": "ความอบอุ่น",
                "trust": "ความไว้ใจ",
                "intimacy": "ความสนิทใจ",
                "understanding": "ความเข้าใจ",
            }
        else:
            labels = {
                "relationship_temperature": "Warmth",
                "trust": "Trust",
                "intimacy": "Intimacy",
                "understanding": "Understanding",
            }
        with self._lock:
            self._sync_from_disk_locked()
            for dim in self.DIMENSIONS:
                val = int(self._data.get(dim, 12))
                emoji = "🟢" if val >= 70 else ("🟡" if val >= 40 else "🔴")
                parts.append(f"{emoji} {labels.get(dim, dim)}: {val}/100")
        return " | ".join(parts)

    def get_all(self) -> dict[str, float]:
        """Return raw dimension dict."""
        with self._lock:
            self._sync_from_disk_locked()
            return dict(self._data)

    def update(self, data: dict[str, float]) -> None:
        """Bulk-update relationship dimensions."""
        with self._lock:
            self._sync_from_disk_locked()
            for k, v in data.items():
                if k in self.DIMENSIONS:
                    self._data[k] = max(0.0, min(100.0, float(v)))
            self._save()
