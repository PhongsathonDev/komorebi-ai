"""
Temporal Memory Index — time-line events that enrich recall with time-aware search.

Events are stored as JSONL lines under ``~/.herandhim/context/memory/timeline.jsonl``.

Each event has:
  - timestamp
  - session_id
  - topic (LLM-extracted label)
  - summary (one-sentence)
  - sentiment (-1 to 1)
  - keywords (list)
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from ..jsonl_utils import append_jsonl, file_signature, get_path_lock, read_jsonl, rewrite_jsonl_atomic

logger = logging.getLogger(__name__)

# ── Pruning thresholds ────────────────────────────────────────────────────────

MAX_MEMORY_EVENTS = 1000   # Events kept in memory (used for fast queries)
MAX_FILE_EVENTS = 20000    # Maximum events kept in the JSONL file
PRUNE_AFTER = 500          # Check pruning every N events added


@dataclass
class TimelineEvent:
    """A single event on the conversation timeline."""

    timestamp: str          # ISO 8601
    session_id: str
    topic: str = "general"
    summary: str = ""
    sentiment: float = 0.0   # -1 to 1
    keywords: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["sentiment"] = round(self.sentiment, 3)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "TimelineEvent":
        return cls(
            timestamp=d.get("timestamp", datetime.now().isoformat()),
            session_id=d.get("session_id", ""),
            topic=d.get("topic", "general"),
            summary=d.get("summary", ""),
            sentiment=float(d.get("sentiment", 0.0)),
            keywords=d.get("keywords", []),
        )


class TemporalMemoryIndex:
    """Time-line index of conversation events with text search."""

    def __init__(self, memory_dir: str | None = None) -> None:
        if memory_dir is None:
            from ... import config as _cfg
            memory_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "memory")
        self._memory_dir = memory_dir
        os.makedirs(self._memory_dir, exist_ok=True)
        self._path = os.path.join(self._memory_dir, "timeline.jsonl")
        self._events: list[TimelineEvent] = []
        self._add_counter = 0  # tracks events since last prune check
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        # Load only the most recent events into memory
        self._load_recent(max_events=MAX_MEMORY_EVENTS)

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        """Legacy full load (kept for backward compatibility)."""
        self._events = [
            TimelineEvent.from_dict(d)
            for d in read_jsonl(self._path, skip_corrupt=True)
        ]
        self._loaded_sig = file_signature(self._path)

    def _load_recent(self, max_events: int = MAX_MEMORY_EVENTS) -> None:
        """Load only the most recent *max_events* from file into memory."""
        raw_events = read_jsonl(self._path, skip_corrupt=True, max_items=max_events)
        self._events = [TimelineEvent.from_dict(d) for d in raw_events]
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load_recent(max_events=MAX_MEMORY_EVENTS)

    def _atomic_append(self, event: TimelineEvent) -> None:
        """Atomically append one event."""
        if not append_jsonl(self._path, event.to_dict()):
            logger.warning("Failed to write timeline event to %s", self._path)
        else:
            self._loaded_sig = file_signature(self._path)

    def _prune_file(self, max_events: int = MAX_FILE_EVENTS) -> None:
        """Trim the JSONL file to at most *max_events* lines (keeps the newest)."""
        if not os.path.isfile(self._path):
            return
        events = read_jsonl(self._path, skip_corrupt=True)
        if len(events) <= max_events:
            return
        trimmed = events[-max_events:]
        if rewrite_jsonl_atomic(self._path, trimmed):
            logger.info("[TemporalIndex] Pruned to %d events.", max_events)
            self._events = [TimelineEvent.from_dict(d) for d in trimmed[-MAX_MEMORY_EVENTS:]]
            self._loaded_sig = file_signature(self._path)

    # ── File-level query helpers ──────────────────────────────────────────────

    def _search_file(self, query: str, time_range: tuple[str, str] | None = None) -> list[TimelineEvent]:
        """Search timeline events directly from file (no memory dependency)."""
        if not os.path.isfile(self._path):
            return []

        q_lower = query.lower()
        tokens = set(re.findall(r"\w+", q_lower))
        results: list[TimelineEvent] = []

        for d in read_jsonl(self._path, skip_corrupt=True):
            try:
                ev = TimelineEvent.from_dict(d)
            except (TypeError, ValueError):
                continue
            if time_range:
                start, end = time_range
                if ev.timestamp < start or ev.timestamp > end:
                    continue
            text = f"{ev.topic} {ev.summary} {' '.join(ev.keywords)}".lower()
            if any(t in text for t in tokens):
                results.append(ev)

        results.sort(key=lambda e: e.timestamp, reverse=True)
        return results

    def _timeline_from_file(self, start: str, end: str) -> list[TimelineEvent]:
        """Read timeline events within a time range directly from file."""
        if not os.path.isfile(self._path):
            return []
        results: list[TimelineEvent] = []
        for d in read_jsonl(self._path, skip_corrupt=True):
            try:
                ev = TimelineEvent.from_dict(d)
            except (TypeError, ValueError):
                continue
            if start <= ev.timestamp <= end:
                results.append(ev)
        return results

    # ── Public API ────────────────────────────────────────────────────────────

    def add_event(self, event: TimelineEvent) -> None:
        """Add a new timeline event and persist it."""
        with self._lock:
            self._sync_from_disk_locked()
            self._events.append(event)
            self._atomic_append(event)
            self._add_counter += 1

            # Limit memory size
            if len(self._events) > MAX_MEMORY_EVENTS:
                self._events = self._events[-MAX_MEMORY_EVENTS:]

            # Periodic file pruning
            if self._add_counter >= PRUNE_AFTER:
                self._prune_file()
                self._add_counter = 0

    def search(self, query: str, time_range: tuple[str, str] | None = None) -> list[TimelineEvent]:
        """Search timeline events by keyword/summary/topic, optionally within a time range.

        *time_range* is a tuple of (start_iso, end_iso), e.g. ("2026-01-01", "2026-02-01").
        Uses file-level search for correctness (memory only holds recent subset).
        """
        with self._lock:
            return self._search_file(query, time_range)

    def get_timeline(self, start: str, end: str) -> list[TimelineEvent]:
        """Return all events within a time range (ISO 8601 strings)."""
        with self._lock:
            return self._timeline_from_file(start, end)

    def get_topics(self) -> list[str]:
        """Return all unique topics, sorted by frequency (most common first).

        Uses in-memory events (recent subset). For full coverage, this is
        limited to the last MAX_MEMORY_EVENTS entries, which after pruning
        covers the last MAX_FILE_EVENTS entries.
        """
        counts: dict[str, int] = defaultdict(int)
        with self._lock:
            self._sync_from_disk_locked()
            for ev in self._events:
                counts[ev.topic] += 1
        return sorted(counts.keys(), key=lambda t: -counts[t])

    def get_sessions(self) -> list[str]:
        """Return all unique session IDs from recent events in memory."""
        with self._lock:
            self._sync_from_disk_locked()
            return list({ev.session_id for ev in self._events})

    def get_summary(self, days: int = 7) -> str:
        """Return a human-readable summary of recent events."""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        # For recent queries, memory events are sufficient (they cover the tail)
        with self._lock:
            self._sync_from_disk_locked()
            recent = [e for e in self._events if e.timestamp >= cutoff]
        if not recent:
            return "No recent timeline events."

        topics = defaultdict(list)
        for ev in recent:
            topics[ev.topic].append(ev)

        lines = [f"Recent conversations ({days} days):"]
        for topic, evts in sorted(topics.items(), key=lambda x: -len(x[1]))[:5]:
            n = len(evts)
            lines.append(f"  - {topic}: {n} event(s)")
            # Show latest summary
            latest = max(evts, key=lambda e: e.timestamp)
            if latest.summary:
                lines.append(f"    \u21b3 {latest.summary}")

        return "\n".join(lines)
