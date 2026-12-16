"""
Soul Crystallization — Long-Term Identity Evolution (Phase 7.3).

Distills rare, relationship-defining moments (``moment``, ``why_it_matters``,
``resonance``) into durable crystals stored separately from ``MEMORY.md`` and
chat compaction history (``context/relationship/soul_crystals.json``).

Design invariants:
  - Never crystallize on every turn: sidecar/milestone events enqueue candidates,
    and a periodic Review Pass (every >= 8 turns or >= 12 hours) evaluates and
    promotes only high-resonance moments.
  - Revocation is soft-only (``status = "revoked"``, keeping ``revoked_at`` and
    ``revoke_reason``) — history is never hard-deleted.
  - Top active highlights are formatted in deterministic order into the Agent's
    Static Prefix (preserving Prompt Cache hits across turns).
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from .. import timectx
from ..jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

REVIEW_MIN_TURNS = 8
REVIEW_MIN_HOURS = 12.0
MIN_RESONANCE_TO_CRYSTALLIZE = 0.65
MAX_ACTIVE_CRYSTALS = 12
MAX_CANDIDATES = 20
STATIC_HIGHLIGHT_COUNT = 5

_VALID_STATUSES = frozenset({"active", "revoked"})


def _norm_text(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


@dataclass
class SoulCrystal:
    """A durable relationship-defining moment integrated into companion identity."""

    id: str
    moment: str
    why_it_matters: str
    resonance: float = 0.7
    status: str = "active"  # active | revoked
    source: str = "sidecar"
    created_at: str = ""
    revoked_at: str = ""
    revoke_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SoulCrystal | None":
        if not isinstance(raw, dict):
            return None
        moment = str(raw.get("moment") or "").strip()[:220]
        why = str(raw.get("why_it_matters") or "").strip()[:240]
        if not moment or not why:
            return None
        try:
            res = float(raw.get("resonance") or 0.7)
        except (TypeError, ValueError):
            res = 0.7
        res = max(0.0, min(1.0, round(res, 3)))
        status = str(raw.get("status") or "active").strip().lower()
        if status not in _VALID_STATUSES:
            status = "active"
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            moment=moment,
            why_it_matters=why,
            resonance=res,
            status=status,
            source=str(raw.get("source") or "sidecar").strip()[:40],
            created_at=str(raw.get("created_at") or ""),
            revoked_at=str(raw.get("revoked_at") or ""),
            revoke_reason=str(raw.get("revoke_reason") or "").strip()[:200],
        )


@dataclass
class CrystalCandidate:
    """Pending candidate awaiting the periodic Soul Crystallization Review Pass."""

    id: str
    moment: str
    why_it_matters: str
    resonance: float = 0.7
    source: str = "sidecar"
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CrystalCandidate | None":
        if not isinstance(raw, dict):
            return None
        moment = str(raw.get("moment") or "").strip()[:220]
        why = str(raw.get("why_it_matters") or "").strip()[:240]
        if not moment or not why:
            return None
        try:
            res = float(raw.get("resonance") or 0.0)
        except (TypeError, ValueError):
            res = 0.0
        res = max(0.0, min(1.0, round(res, 3)))
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            moment=moment,
            why_it_matters=why,
            resonance=res,
            source=str(raw.get("source") or "sidecar").strip()[:40],
            created_at=str(raw.get("created_at") or ""),
        )


_REVIEW_PROMPT = """\
You are reviewing candidate relationship moments for long-term Soul Crystallization.
Select at most {max_promote} truly significant moments that genuinely shape how the
companion understands and relates to this user. Skip routine chatter.
Return JSON ONLY:
{{"keep": [{{"id": "candidate_id", "moment": "...", "why_it_matters": "...", "resonance": 0.85}}]}}
Return {{"keep": []}} if none qualify.
"""


class SoulCrystallizationStore:
    """Thread-safe JSON store for soul crystal candidates, crystals, and revocations."""

    def __init__(self, rel_dir: str | None = None) -> None:
        if rel_dir is None:
            from ... import config as _cfg
            rel_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "relationship")
        self._dir = rel_dir
        os.makedirs(self._dir, exist_ok=True)
        self._path = os.path.join(self._dir, "soul_crystals.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._crystals: list[SoulCrystal] = []
        self._candidates: list[CrystalCandidate] = []
        self._turns_since_review: int = 0
        self._last_review_ts: float = 0.0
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
                raise ValueError("invalid soul_crystals.json")
            self._crystals = [
                c for raw in (data.get("crystals") or [])
                if (c := SoulCrystal.from_dict(raw)) is not None
            ]
            self._candidates = [
                c for raw in (data.get("candidates") or [])
                if (c := CrystalCandidate.from_dict(raw)) is not None
            ][-MAX_CANDIDATES:]
            self._turns_since_review = max(0, int(data.get("turns_since_review") or 0))
            self._last_review_ts = float(data.get("last_review_ts") or 0.0)
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._crystals = []
            self._candidates = []
            self._turns_since_review = 0
            self._last_review_ts = 0.0
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        payload = {
            "turns_since_review": self._turns_since_review,
            "last_review_ts": self._last_review_ts,
            "candidates": [c.to_dict() for c in self._candidates[-MAX_CANDIDATES:]],
            "crystals": [c.to_dict() for c in self._crystals],
        }
        atomic_write_json(self._path, payload)
        self._loaded_sig = file_signature(self._path)

    # ── Candidate Queue & Review Cadence ─────────────────────────────────────

    def queue_candidate(
        self,
        moment: str,
        why_it_matters: str,
        resonance: float,
        *,
        source: str = "sidecar",
        now: datetime | None = None,
    ) -> CrystalCandidate | None:
        """Queue a candidate moment for the next periodic review pass."""
        clean_moment = (moment or "").strip()[:220]
        clean_why = (why_it_matters or "").strip()[:240]
        try:
            res = max(0.0, min(1.0, round(float(resonance), 3)))
        except (TypeError, ValueError):
            res = 0.0
        if not clean_moment or not clean_why or res <= 0.0:
            return None

        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        norm_m = _norm_text(clean_moment)

        with self._lock:
            self._sync_from_disk_locked()
            # Skip if already crystallized (active) or queued with same moment
            for existing in self._crystals:
                if existing.status == "active" and _norm_text(existing.moment) == norm_m:
                    return None
            for cand in self._candidates:
                if _norm_text(cand.moment) == norm_m:
                    if res > cand.resonance:
                        cand.resonance = res
                        cand.why_it_matters = clean_why
                        self._save_locked()
                    return CrystalCandidate.from_dict(cand.to_dict())

            cand = CrystalCandidate(
                id=uuid.uuid4().hex[:8],
                moment=clean_moment,
                why_it_matters=clean_why,
                resonance=res,
                source=(source or "sidecar").strip()[:40],
                created_at=cur_iso,
            )
            self._candidates.append(cand)
            self._candidates = self._candidates[-MAX_CANDIDATES:]
            self._save_locked()
            return CrystalCandidate.from_dict(cand.to_dict())

    def record_turn(self) -> int:
        with self._lock:
            self._sync_from_disk_locked()
            self._turns_since_review += 1
            self._save_locked()
            return self._turns_since_review

    def should_run_review(self, *, now_ts: float | None = None) -> bool:
        cur = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self._sync_from_disk_locked()
            if not self._candidates:
                return False
            if self._turns_since_review >= REVIEW_MIN_TURNS:
                return True
            if self._last_review_ts > 0.0 and (cur - self._last_review_ts) >= (REVIEW_MIN_HOURS * 3600.0):
                return True
            return False

    def _promote_locked(
        self,
        moment: str,
        why_it_matters: str,
        resonance: float,
        *,
        source: str,
        cur_iso: str,
    ) -> SoulCrystal | None:
        norm_m = _norm_text(moment)
        for existing in self._crystals:
            if existing.status == "active" and _norm_text(existing.moment) == norm_m:
                if resonance > existing.resonance:
                    existing.resonance = resonance
                return None

        crystal = SoulCrystal(
            id=uuid.uuid4().hex[:8],
            moment=moment[:220],
            why_it_matters=why_it_matters[:240],
            resonance=max(0.0, min(1.0, round(float(resonance), 3))),
            status="active",
            source=source[:40],
            created_at=cur_iso,
        )
        self._crystals.append(crystal)

        # Keep active crystal count bounded without deleting history
        active = [c for c in self._crystals if c.status == "active"]
        while len(active) > MAX_ACTIVE_CRYSTALS:
            # Retire lowest-resonance (tie-break oldest) active crystal softly
            active.sort(key=lambda c: (c.resonance, c.created_at, c.id))
            lowest = active.pop(0)
            lowest.status = "revoked"
            lowest.revoked_at = cur_iso
            lowest.revoke_reason = "superseded_by_higher_resonance_crystal"

        return crystal

    def _llm_select_candidates(
        self,
        provider: Any,
        candidates: list[CrystalCandidate],
        *,
        max_promote: int,
    ) -> list[dict[str, Any]] | None:
        if provider is None or not candidates:
            return None
        cand_payload = [c.to_dict() for c in candidates]
        messages = [
            {"role": "system", "content": _REVIEW_PROMPT.format(max_promote=max_promote)},
            {"role": "user", "content": json.dumps(cand_payload, ensure_ascii=False)},
        ]
        try:
            resp = provider.chat(messages=messages, tools=[])
            raw = (resp.choices[0].message.content or "").strip()
            start = raw.find("{")
            end = raw.rfind("}")
            if start >= 0 and end > start:
                raw = raw[start : end + 1]
            data = json.loads(raw)
            keep = data.get("keep") if isinstance(data, dict) else None
            if isinstance(keep, list):
                return [item for item in keep[:max_promote] if isinstance(item, dict)]
        except Exception:
            logger.debug("[soul_crystallization] LLM review fallback to deterministic", exc_info=True)
        return None

    def run_review_pass(
        self,
        *,
        provider: Any = None,
        force: bool = False,
        now: datetime | None = None,
        now_ts: float | None = None,
        max_promote: int = 2,
    ) -> list[SoulCrystal]:
        """Evaluate queued candidates and promote high-resonance ones into crystals."""
        cur_ts = time.time() if now_ts is None else float(now_ts)
        if not force and not self.should_run_review(now_ts=cur_ts):
            return []

        with self._lock:
            self._sync_from_disk_locked()
            candidates = list(self._candidates)
        if not candidates:
            return []

        llm_kept = self._llm_select_candidates(provider, candidates, max_promote=max_promote)
        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        promoted: list[SoulCrystal] = []

        with self._lock:
            self._sync_from_disk_locked()
            cand_by_id = {c.id: c for c in self._candidates}
            if llm_kept is not None:
                for item in llm_kept[:max_promote]:
                    cid = str(item.get("id") or "").strip()
                    orig = cand_by_id.get(cid)
                    moment = str(item.get("moment") or (orig.moment if orig else "")).strip()
                    why = str(item.get("why_it_matters") or (orig.why_it_matters if orig else "")).strip()
                    try:
                        res = float(item.get("resonance") or (orig.resonance if orig else 0.0))
                    except (TypeError, ValueError):
                        res = orig.resonance if orig else 0.0
                    if moment and why and res >= MIN_RESONANCE_TO_CRYSTALLIZE:
                        c = self._promote_locked(
                            moment,
                            why,
                            res,
                            source=(orig.source if orig else "review"),
                            cur_iso=cur_iso,
                        )
                        if c is not None:
                            promoted.append(SoulCrystal.from_dict(c.to_dict()))  # type: ignore[arg-type]
            else:
                qualified = [
                    c for c in self._candidates
                    if c.resonance >= MIN_RESONANCE_TO_CRYSTALLIZE
                ]
                qualified.sort(key=lambda c: (c.resonance, c.created_at), reverse=True)
                for c_item in qualified[:max_promote]:
                    c = self._promote_locked(
                        c_item.moment,
                        c_item.why_it_matters,
                        c_item.resonance,
                        source=c_item.source,
                        cur_iso=cur_iso,
                    )
                    if c is not None:
                        promoted.append(SoulCrystal.from_dict(c.to_dict()))  # type: ignore[arg-type]

            self._candidates = []
            self._turns_since_review = 0
            self._last_review_ts = cur_ts
            self._save_locked()

        return [p for p in promoted if p is not None]

    def crystallize_direct(
        self,
        moment: str,
        why_it_matters: str,
        resonance: float = 0.85,
        *,
        source: str = "milestone",
        now: datetime | None = None,
    ) -> SoulCrystal | None:
        """Directly crystallize a verified defining moment (e.g., official milestone)."""
        clean_moment = (moment or "").strip()[:220]
        clean_why = (why_it_matters or "").strip()[:240]
        if not clean_moment or not clean_why:
            return None
        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with self._lock:
            self._sync_from_disk_locked()
            c = self._promote_locked(
                clean_moment,
                clean_why,
                resonance,
                source=source,
                cur_iso=cur_iso,
            )
            self._save_locked()
            return SoulCrystal.from_dict(c.to_dict()) if c is not None else None

    def revoke(
        self,
        crystal_id: str,
        reason: str = "",
        *,
        now: datetime | None = None,
    ) -> bool:
        """Soft-revoke a crystal while preserving its record in history."""
        cur_iso = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with self._lock:
            self._sync_from_disk_locked()
            for c in self._crystals:
                if c.id == crystal_id and c.status == "active":
                    c.status = "revoked"
                    c.revoked_at = cur_iso
                    c.revoke_reason = (reason or "revoked").strip()[:200]
                    self._save_locked()
                    return True
            return False

    # ── Queries & Static Prefix Formatting ───────────────────────────────────

    def list_active(self) -> list[SoulCrystal]:
        with self._lock:
            self._sync_from_disk_locked()
            return [
                SoulCrystal.from_dict(c.to_dict())  # type: ignore[misc]
                for c in self._crystals
                if c.status == "active"
            ]

    def list_all(self) -> list[SoulCrystal]:
        with self._lock:
            self._sync_from_disk_locked()
            return [
                SoulCrystal.from_dict(c.to_dict())  # type: ignore[misc]
                for c in self._crystals
            ]

    def list_candidates(self) -> list[CrystalCandidate]:
        with self._lock:
            self._sync_from_disk_locked()
            return [
                CrystalCandidate.from_dict(c.to_dict())  # type: ignore[misc]
                for c in self._candidates
            ]

    def get_top_highlights(self, limit: int = STATIC_HIGHLIGHT_COUNT) -> list[SoulCrystal]:
        """Deterministic ordering so Static Prefix stays byte-identical for Prompt Cache."""
        active = self.list_active()
        active.sort(key=lambda c: (-c.resonance, c.created_at, c.id))
        return active[: max(0, int(limit))]

    def format_static_prefix(
        self,
        *,
        limit: int = STATIC_HIGHLIGHT_COUNT,
        is_thai: bool = False,
    ) -> str:
        """Format top active soul crystals for injection into the Static Prefix."""
        highlights = self.get_top_highlights(limit=limit)
        if not highlights:
            return ""
        if is_thai:
            header = "\n\n## ความทรงจำตกผลึกในตัวตน (Crystallized Moments)"
            intro = "ช่วงเวลาสำคัญเหล่านี้หล่อหลอมความผูกพันของเธอกับอีกฝ่ายโดยธรรมชาติ (ไม่ต้องท่องซ้ำทุกประโยค):"
        else:
            header = "\n\n## Crystallized Relationship Moments"
            intro = "These defining moments quietly shape who you are with them (let them color your warmth naturally, never recite them):"
        lines = [header, intro]
        for h in highlights:
            lines.append(f"- {h.moment} — {h.why_it_matters}")
        return "\n".join(lines)


__all__ = [
    "CrystalCandidate",
    "MAX_ACTIVE_CRYSTALS",
    "MIN_RESONANCE_TO_CRYSTALLIZE",
    "REVIEW_MIN_HOURS",
    "REVIEW_MIN_TURNS",
    "STATIC_HIGHLIGHT_COUNT",
    "SoulCrystal",
    "SoulCrystallizationStore",
]
