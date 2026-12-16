"""
Narrative Memory Arcs — Storyline Memory (Phase 7.2).

Groups ongoing user and relationship events into coherent multi-turn / multi-day
storylines (``open`` -> ``closed``), sharing the ``MiniArc`` schema conventions
from ``herandhim.core.life_world`` (``id``, ``title``, ``owner``, ``status``,
``stage_note``, ``outcome``, ``created_at``, ``updated_at``).

Persisted to ``context/memory/narrative_arcs.json`` and surfaced in the
volatile prompt tail within a strict <= 80-token budget so the companion can
follow up on unfinished chapters and celebrate closures naturally.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .. import timectx
from ..jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

MAX_OPEN_ARCS = 5
MAX_TOTAL_ARCS = 40
MAX_ARC_EVENTS = 12
VOLATILE_MAX_TOKENS = 80
CHARS_PER_TOKEN = 4

_VALID_OWNERS = frozenset({"user", "relationship", "companion"})
_VALID_STATUSES = frozenset({"open", "closed"})


def _norm_title(title: str) -> str:
    return " ".join((title or "").strip().lower().split())


@dataclass
class NarrativeArc:
    """Ongoing or closed storyline in the user's life or the relationship."""

    id: str
    title: str
    owner: str = "user"  # user | relationship | companion
    status: str = "open"  # open | closed
    stage_note: str = ""
    outcome: str = ""
    events: list[dict[str, str]] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    closed_at: str = ""
    celebrated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_mini_arc_dict(self) -> dict[str, Any]:
        """Project onto the Phase 6.2 MiniArc schema for cross-compatibility."""
        return {
            "id": self.id,
            "title": self.title,
            "owner": self.owner,
            "status": self.status,
            "stage_note": self.stage_note,
            "day_count": 1,
            "needs_user_advice": False,
            "user_advice": "",
            "outcome": self.outcome,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NarrativeArc | None":
        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title") or "").strip()[:120]
        if not title:
            return None
        owner = str(raw.get("owner") or "user").strip().lower()
        if owner not in _VALID_OWNERS:
            owner = "user"
        status = str(raw.get("status") or "open").strip().lower()
        if status not in _VALID_STATUSES:
            status = "open"
        events_raw = raw.get("events") or []
        events: list[dict[str, str]] = []
        if isinstance(events_raw, list):
            for ev in events_raw[-MAX_ARC_EVENTS:]:
                if isinstance(ev, dict) and str(ev.get("note") or "").strip():
                    events.append({
                        "ts": str(ev.get("ts") or ""),
                        "note": str(ev["note"]).strip()[:200],
                    })
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            title=title,
            owner=owner,
            status=status,
            stage_note=str(raw.get("stage_note") or "").strip()[:200],
            outcome=str(raw.get("outcome") or "").strip()[:200],
            events=events,
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            closed_at=str(raw.get("closed_at") or ""),
            celebrated=bool(raw.get("celebrated", False)),
        )


class NarrativeArcStore:
    """Thread-safe JSON store for user and relationship narrative arcs."""

    def __init__(self, memory_dir: str | None = None) -> None:
        if memory_dir is None:
            from ... import config as _cfg
            memory_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "memory")
        self._dir = memory_dir
        os.makedirs(self._dir, exist_ok=True)
        self._path = os.path.join(self._dir, "narrative_arcs.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._arcs: list[NarrativeArc] = []
        self._load()

    @property
    def path(self) -> str:
        return self._path

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            self._save_locked()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("invalid narrative_arcs.json")
            raw_arcs = data.get("arcs") or []
            parsed: list[NarrativeArc] = []
            if isinstance(raw_arcs, list):
                for item in raw_arcs:
                    arc = NarrativeArc.from_dict(item)
                    if arc is not None:
                        parsed.append(arc)
            self._arcs = parsed[-MAX_TOTAL_ARCS:]
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._arcs = []
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        if len(self._arcs) > MAX_TOTAL_ARCS:
            # Keep open arcs plus the most recent closed arcs
            open_arcs = [a for a in self._arcs if a.status == "open"]
            closed_arcs = [a for a in self._arcs if a.status == "closed"]
            keep_closed = max(0, MAX_TOTAL_ARCS - len(open_arcs))
            self._arcs = open_arcs + closed_arcs[-keep_closed:]
        payload = {"arcs": [a.to_dict() for a in self._arcs]}
        atomic_write_json(self._path, payload)
        self._loaded_sig = file_signature(self._path)

    def _find_match_locked(
        self,
        *,
        arc_id: str = "",
        title: str = "",
        owner: str | None = None,
        prefer_open: bool = True,
    ) -> NarrativeArc | None:
        if arc_id:
            for a in self._arcs:
                if a.id == arc_id:
                    return a
        norm_t = _norm_title(title)
        if not norm_t:
            return None
        candidates = list(reversed(self._arcs))
        if prefer_open:
            for a in candidates:
                if a.status == "open" and (owner is None or a.owner == owner) and _norm_title(a.title) == norm_t:
                    return a
            for a in candidates:
                if a.status == "open" and (owner is None or a.owner == owner) and (
                    norm_t in _norm_title(a.title) or _norm_title(a.title) in norm_t
                ):
                    return a
        for a in candidates:
            if (owner is None or a.owner == owner) and _norm_title(a.title) == norm_t:
                return a
        return None

    # ── Queries ──────────────────────────────────────────────────────────────

    def list_all(self, *, owner: str | None = None) -> list[NarrativeArc]:
        with self._lock:
            self._sync_from_disk_locked()
            out = []
            for a in self._arcs:
                if owner and a.owner != owner:
                    continue
                copy = NarrativeArc.from_dict(a.to_dict())
                if copy is not None:
                    out.append(copy)
            return out

    def list_open(self, *, owner: str | None = None) -> list[NarrativeArc]:
        return [a for a in self.list_all(owner=owner) if a.status == "open"]

    def list_recently_closed(
        self,
        *,
        days: int = 3,
        uncelebrated_only: bool = False,
        now: datetime | None = None,
    ) -> list[NarrativeArc]:
        ref = now or timectx.now_in_bot_tz()
        cutoff = ref - timedelta(days=max(1, int(days)))
        results: list[NarrativeArc] = []
        for a in self.list_all():
            if a.status != "closed":
                continue
            if uncelebrated_only and a.celebrated:
                continue
            ts_str = a.closed_at or a.updated_at
            if ts_str:
                try:
                    dt = datetime.fromisoformat(ts_str)
                    if dt.tzinfo is None and ref.tzinfo is not None:
                        dt = dt.replace(tzinfo=ref.tzinfo)
                    if dt < cutoff:
                        continue
                except ValueError:
                    pass
            results.append(a)
        return results

    # ── Mutations ────────────────────────────────────────────────────────────

    def open_arc(
        self,
        title: str,
        *,
        owner: str = "user",
        stage_note: str = "",
        now: datetime | None = None,
    ) -> NarrativeArc:
        clean_title = (title or "").strip()[:120]
        if not clean_title:
            raise ValueError("title must not be empty")
        clean_owner = owner if owner in _VALID_OWNERS else "user"
        cur_dt = now or timectx.now_in_bot_tz()
        cur_iso = cur_dt.isoformat(timespec="seconds")
        clean_note = (stage_note or "").strip()[:200]

        with self._lock:
            self._sync_from_disk_locked()
            existing = self._find_match_locked(title=clean_title, owner=clean_owner, prefer_open=True)
            if existing is not None and existing.status == "open":
                if clean_note and clean_note != existing.stage_note:
                    existing.stage_note = clean_note
                    existing.events.append({"ts": cur_iso, "note": clean_note})
                    existing.events = existing.events[-MAX_ARC_EVENTS:]
                existing.updated_at = cur_iso
                self._save_locked()
                return NarrativeArc.from_dict(existing.to_dict())  # type: ignore[return-value]

            # Cap open arcs at MAX_OPEN_ARCS by closing oldest open arc
            open_list = [a for a in self._arcs if a.status == "open"]
            while len(open_list) >= MAX_OPEN_ARCS:
                oldest = open_list.pop(0)
                oldest.status = "closed"
                oldest.closed_at = cur_iso
                oldest.updated_at = cur_iso
                if not oldest.outcome:
                    oldest.outcome = "auto-archived as newer storylines opened"

            events = [{"ts": cur_iso, "note": clean_note}] if clean_note else []
            arc = NarrativeArc(
                id=uuid.uuid4().hex[:8],
                title=clean_title,
                owner=clean_owner,
                status="open",
                stage_note=clean_note,
                outcome="",
                events=events,
                created_at=cur_iso,
                updated_at=cur_iso,
                closed_at="",
                celebrated=False,
            )
            self._arcs.append(arc)
            self._save_locked()
            return NarrativeArc.from_dict(arc.to_dict())  # type: ignore[return-value]

    def update_arc(
        self,
        arc_id_or_title: str,
        note: str,
        *,
        owner: str | None = None,
        now: datetime | None = None,
    ) -> NarrativeArc | None:
        clean_note = (note or "").strip()[:200]
        if not clean_note:
            return None
        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")

        with self._lock:
            self._sync_from_disk_locked()
            target = self._find_match_locked(
                arc_id=arc_id_or_title,
                title=arc_id_or_title,
                owner=owner,
                prefer_open=True,
            )
            if target is None:
                return None
            target.stage_note = clean_note
            target.events.append({"ts": cur_iso, "note": clean_note})
            target.events = target.events[-MAX_ARC_EVENTS:]
            target.updated_at = cur_iso
            self._save_locked()
            return NarrativeArc.from_dict(target.to_dict())

    def close_arc(
        self,
        arc_id_or_title: str,
        outcome: str = "",
        *,
        owner: str | None = None,
        now: datetime | None = None,
    ) -> NarrativeArc | None:
        clean_outcome = (outcome or "").strip()[:200]
        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")

        with self._lock:
            self._sync_from_disk_locked()
            target = self._find_match_locked(
                arc_id=arc_id_or_title,
                title=arc_id_or_title,
                owner=owner,
                prefer_open=True,
            )
            if target is None:
                return None
            target.status = "closed"
            if clean_outcome:
                target.outcome = clean_outcome
                target.stage_note = clean_outcome
                target.events.append({"ts": cur_iso, "note": f"[closed] {clean_outcome}"[:200]})
                target.events = target.events[-MAX_ARC_EVENTS:]
            target.closed_at = cur_iso
            target.updated_at = cur_iso
            self._save_locked()
            return NarrativeArc.from_dict(target.to_dict())

    def mark_celebrated(self, arc_ids: list[str]) -> None:
        if not arc_ids:
            return
        id_set = set(arc_ids)
        changed = False
        with self._lock:
            self._sync_from_disk_locked()
            for a in self._arcs:
                if a.id in id_set and not a.celebrated:
                    a.celebrated = True
                    changed = True
            if changed:
                self._save_locked()

    def apply_sidecar_update(
        self,
        arc_payload: dict[str, str],
        *,
        now: datetime | None = None,
    ) -> NarrativeArc | None:
        if not isinstance(arc_payload, dict):
            return None
        action = str(arc_payload.get("action") or "").strip().lower()
        title = str(arc_payload.get("title") or "").strip()
        if not action or not title:
            return None
        owner = str(arc_payload.get("owner") or "user").strip().lower()
        if owner not in ("user", "relationship"):
            owner = "user"
        note = str(arc_payload.get("note") or "").strip()
        outcome = str(arc_payload.get("outcome") or "").strip()

        if action == "open":
            return self.open_arc(title, owner=owner, stage_note=note, now=now)
        if action == "update":
            updated = self.update_arc(title, note, owner=owner, now=now)
            if updated is None:
                return self.open_arc(title, owner=owner, stage_note=note, now=now)
            return updated
        if action == "close":
            closed = self.close_arc(title, outcome or note, owner=owner, now=now)
            if closed is None:
                # Create and immediately close if it wasn't opened beforehand
                created = self.open_arc(title, owner=owner, stage_note=note, now=now)
                return self.close_arc(created.id, outcome or note, now=now)
            return closed
        return None

    # ── Prompt Integration (<= 80 tokens) & Proactive Candidates ─────────────

    def format_for_volatile(
        self,
        *,
        is_thai: bool = True,
        max_tokens: int = VOLATILE_MAX_TOKENS,
        now: datetime | None = None,
    ) -> tuple[str, list[str]]:
        """Format open arcs (and uncelebrated closures) strictly within *max_tokens*."""
        open_arcs = self.list_open()
        recent_closed = self.list_recently_closed(days=2, uncelebrated_only=True, now=now)
        if not open_arcs and not recent_closed:
            return "", []

        max_chars = max(60, int(max_tokens) * CHARS_PER_TOKEN)
        prefix = "🧵 เส้นเรื่องค้างคา:" if is_thai else "🧵 Open arcs:"
        celebrated_ids: list[str] = []
        items: list[str] = []

        for a in reversed(open_arcs[-3:]):
            note_part = f" ({a.stage_note[:38]})" if a.stage_note else ""
            items.append(f"{a.title[:40]}{note_part}")

        for c in recent_closed[:1]:
            celebrated_ids.append(c.id)
            out_txt = c.outcome[:36] if c.outcome else ("เพิ่งจบ" if is_thai else "just wrapped")
            items.append(f"[✓ {c.title[:32]}: {out_txt}]")

        body = f"{prefix} " + " | ".join(items)
        if len(body) > max_chars:
            # Trim aggressively to guarantee token budget compliance
            trimmed_items: list[str] = []
            running = len(prefix) + 1
            for item in items:
                sep = 3 if trimmed_items else 0
                if running + sep + len(item) <= max_chars:
                    trimmed_items.append(item)
                    running += sep + len(item)
                else:
                    avail = max_chars - running - sep - 1
                    if avail >= 12:
                        trimmed_items.append(item[:avail] + "…")
                    break
            if trimmed_items:
                body = f"{prefix} " + " | ".join(trimmed_items)
            if len(body) > max_chars:
                body = body[: max_chars - 1].rstrip() + "…"

        return body, celebrated_ids

    def get_proactive_candidates(self) -> list[dict[str, Any]]:
        """Generate Unified Proactive Gate candidates from open user/relationship arcs."""
        cands: list[dict[str, Any]] = []
        for a in self.list_open()[:2]:
            cands.append({
                "id": f"narrative_arc:{a.id}",
                "source": "narrative_arc",
                "topic": a.title,
                "prompt_hint": (
                    f"Follow up naturally on their ongoing storyline '{a.title}'"
                    + (f" ({a.stage_note})" if a.stage_note else "")
                    + " — show you genuinely remember and care how it's going."
                ),
                "priority": 64,
                "urgency": 0.65,
                "arc_id": a.id,
            })
        return cands


__all__ = [
    "MAX_OPEN_ARCS",
    "MAX_TOTAL_ARCS",
    "NarrativeArc",
    "NarrativeArcStore",
    "VOLATILE_MAX_TOKENS",
]
