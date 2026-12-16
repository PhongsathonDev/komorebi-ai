"""
Attunement — Evidence-backed User Understanding (Phase 7.1).

Separates ephemeral per-turn reading (``CurrentRead``) from slowly accumulated,
evidence-backed habits/preferences (``LearnedPattern``) across 5 categories:
  - ``tone``
  - ``cadence``
  - ``topic_affinity``
  - ``response_shape``
  - ``relational``

Anti-hallucination & anti-overfitting safeguards:
  - Every new observation MUST supply a verbatim substring quote verified against
    the user's actual message (``verify_verbatim_quote``). Fabricated/paraphrased
    quotes are silently discarded.
  - Maturity lifecycle: ``immature`` (1–2) -> ``forming`` (>=3) -> ``known`` (>=10),
    or ``falsified`` when contradicted enough times.
  - Only ``forming`` and ``known`` patterns are surfaced in the prompt, subject to
    an address cooldown (~6 hours) so the companion never acts creepy or repetitive.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

ATTUNEMENT_CATEGORIES: tuple[str, ...] = (
    "tone",
    "cadence",
    "topic_affinity",
    "response_shape",
    "relational",
)
_VALID_CATEGORIES = frozenset(ATTUNEMENT_CATEGORIES)
_VALID_MATURITIES = frozenset({"immature", "forming", "known", "falsified"})

MATURITY_FORMING_THRESHOLD = 3
MATURITY_KNOWN_THRESHOLD = 10
FALSIFIED_CONTRADICTION_THRESHOLD = 3
ADDRESS_COOLDOWN_HOURS = 6.0
CURRENT_READ_MAX_AGE_SECONDS = 3600.0
MAX_PATTERNS = 40
MAX_EVIDENCE_QUOTES = 12

_WS_RE = re.compile(r"\s+")
_KEY_RE = re.compile(r"[^a-z0-9_]+")
_PLAYFUL_RE = re.compile(r"(555+|ฮ่าๆ|อิอิ|แง+|haha+|lol+|lmao|🤣|😂|😜|😝)", re.IGNORECASE)
_TIRED_SAD_RE = re.compile(
    r"(เหนื่อย|ท้อ|เครียด|เศร้า|เหงา|(?<!ขำ)ไม่ไหว|ง่วง|burnout|exhausted|tired|stressed|sad|lonely)",
    re.IGNORECASE,
)
_GUARDED_RE = re.compile(r"^(อืม+|อือ|เค|ครับ|ค่ะ|ok|okay|k|fine|idk|ช่างเถอะ)\W*$", re.IGNORECASE)


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", (text or "").strip()).lower()


def _normalize_key(raw: str) -> str:
    slug = _KEY_RE.sub("_", (raw or "").strip().lower()).strip("_")
    return slug[:64]


def verify_verbatim_quote(quote: str, user_input: str) -> bool:
    """Verify that *quote* is an actual verbatim substring of *user_input*.

    Collapses repeated whitespace and compares case-insensitively so minor line
    breaks don't reject genuine quotes, while requiring at least 2 non-space chars.
    """
    q = _norm_ws(quote)
    src = _norm_ws(user_input)
    if not q or not src:
        return False
    if len(q.replace(" ", "")) < 2:
        return False
    return q in src


def infer_current_read(user_input: str) -> dict[str, str]:
    """Zero-LLM heuristic fallback for CurrentRead when the sidecar omits it."""
    text = (user_input or "").strip()
    if not text:
        return {}

    length = len(text)
    if length <= 18:
        cadence = "short_burst"
    elif length >= 180 or text.count("\n") >= 2:
        cadence = "long_vent"
    else:
        cadence = "steady"

    if _GUARDED_RE.match(text):
        tone = "guarded"
        emotion = "reserved"
        direction = "pulling_back"
    elif _TIRED_SAD_RE.search(text):
        tone = "vulnerable"
        emotion = "tired_or_stressed"
        direction = "seeking_comfort" if length < 120 else "venting"
    elif _PLAYFUL_RE.search(text):
        tone = "playful"
        emotion = "lighthearted"
        direction = "bantering"
    else:
        tone = "warm" if any(c in text for c in ("😊", "🥰", "❤", "💕", "ขอบคุณ", "คิดถึง")) else "casual"
        emotion = "calm"
        direction = "sharing_news" if length >= 60 else "conversational"

    return {
        "tone": tone,
        "cadence": cadence,
        "emotion": emotion,
        "direction": direction,
    }


@dataclass
class CurrentRead:
    """Ephemeral snapshot of the user's current tone, cadence, emotion, and direction."""

    tone: str = ""
    cadence: str = ""
    emotion: str = ""
    direction: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CurrentRead":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            tone=str(raw.get("tone") or "").strip()[:48],
            cadence=str(raw.get("cadence") or "").strip()[:48],
            emotion=str(raw.get("emotion") or "").strip()[:48],
            direction=str(raw.get("direction") or "").strip()[:48],
            updated_at=float(raw.get("updated_at") or 0.0),
        )

    def is_fresh(self, now_ts: float | None = None, max_age_seconds: float = CURRENT_READ_MAX_AGE_SECONDS) -> bool:
        if not (self.tone or self.cadence or self.emotion or self.direction):
            return False
        if self.updated_at <= 0.0:
            return False
        cur = time.time() if now_ts is None else float(now_ts)
        return (cur - self.updated_at) <= max_age_seconds


@dataclass
class LearnedPattern:
    """Longitudinal user pattern with maturity lifecycle and verbatim evidence."""

    id: str
    category: str
    key: str
    description: str
    maturity: str = "immature"
    evidence_count: int = 0
    evidence_quotes: list[dict[str, Any]] = field(default_factory=list)
    contradiction_count: int = 0
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    last_addressed_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "key": self.key,
            "description": self.description,
            "maturity": self.maturity,
            "evidence_count": self.evidence_count,
            "evidence_quotes": list(self.evidence_quotes),
            "contradiction_count": self.contradiction_count,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "last_addressed_at": self.last_addressed_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LearnedPattern | None":
        if not isinstance(raw, dict):
            return None
        cat = str(raw.get("category") or "").strip().lower()
        key = _normalize_key(str(raw.get("key") or ""))
        desc = str(raw.get("description") or "").strip()
        if cat not in _VALID_CATEGORIES or not key or not desc:
            return None
        pid = str(raw.get("id") or f"{cat}:{key}")
        mat = str(raw.get("maturity") or "immature").strip().lower()
        if mat not in _VALID_MATURITIES:
            mat = "immature"
        quotes_raw = raw.get("evidence_quotes") or []
        quotes: list[dict[str, Any]] = []
        if isinstance(quotes_raw, list):
            for q in quotes_raw[-MAX_EVIDENCE_QUOTES:]:
                if isinstance(q, dict) and str(q.get("quote") or "").strip():
                    quotes.append({
                        "quote": str(q["quote"]).strip()[:200],
                        "ts": float(q.get("ts") or 0.0),
                    })
                elif isinstance(q, str) and q.strip():
                    quotes.append({"quote": q.strip()[:200], "ts": 0.0})
        return cls(
            id=pid,
            category=cat,
            key=key,
            description=desc[:180],
            maturity=mat,
            evidence_count=max(0, int(raw.get("evidence_count") or 0)),
            evidence_quotes=quotes,
            contradiction_count=max(0, int(raw.get("contradiction_count") or 0)),
            first_seen_at=float(raw.get("first_seen_at") or 0.0),
            last_seen_at=float(raw.get("last_seen_at") or 0.0),
            last_addressed_at=float(raw.get("last_addressed_at") or 0.0),
        )


def _compute_maturity(evidence_count: int, contradiction_count: int, current_maturity: str) -> str:
    if current_maturity == "falsified":
        return "falsified"
    if contradiction_count >= FALSIFIED_CONTRADICTION_THRESHOLD:
        return "falsified"
    if evidence_count < MATURITY_FORMING_THRESHOLD and contradiction_count >= 2:
        return "falsified"
    if evidence_count >= MATURITY_KNOWN_THRESHOLD:
        return "known"
    if evidence_count >= MATURITY_FORMING_THRESHOLD:
        return "forming"
    return "immature"


class AttunementStore:
    """Thread-safe JSON-backed store for CurrentRead and LearnedPatterns."""

    def __init__(self, affect_dir: str | None = None) -> None:
        if affect_dir is None:
            from .. import config as _cfg
            affect_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "affect")
        self._dir = affect_dir
        os.makedirs(self._dir, exist_ok=True)
        self._path = os.path.join(self._dir, "attunement.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._current_read = CurrentRead()
        self._patterns: dict[str, LearnedPattern] = {}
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
                raise ValueError("invalid attunement.json")
            self._current_read = CurrentRead.from_dict(data.get("current_read"))
            loaded: dict[str, LearnedPattern] = {}
            for raw_p in (data.get("patterns") or []):
                pat = LearnedPattern.from_dict(raw_p)
                if pat is not None:
                    loaded[pat.id] = pat
            self._patterns = loaded
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._current_read = CurrentRead()
            self._patterns = {}
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        patterns_list = list(self._patterns.values())
        if len(patterns_list) > MAX_PATTERNS:
            # Keep active/higher-evidence patterns first; drop oldest immature/falsified
            patterns_list.sort(
                key=lambda p: (
                    p.maturity in ("known", "forming"),
                    p.maturity != "falsified",
                    p.evidence_count,
                    p.last_seen_at,
                ),
                reverse=True,
            )
            patterns_list = patterns_list[:MAX_PATTERNS]
            self._patterns = {p.id: p for p in patterns_list}

        payload = {
            "current_read": self._current_read.to_dict(),
            "patterns": [p.to_dict() for p in self._patterns.values()],
        }
        atomic_write_json(self._path, payload)
        self._loaded_sig = file_signature(self._path)

    # ── CurrentRead API ──────────────────────────────────────────────────────

    def get_current_read(self) -> CurrentRead:
        with self._lock:
            self._sync_from_disk_locked()
            return CurrentRead.from_dict(self._current_read.to_dict())

    def update_current_read(
        self,
        read_data: dict[str, str],
        *,
        now_ts: float | None = None,
    ) -> CurrentRead:
        cur = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self._sync_from_disk_locked()
            tone = str(read_data.get("tone") or "").strip()[:48]
            cadence = str(read_data.get("cadence") or "").strip()[:48]
            emotion = str(read_data.get("emotion") or "").strip()[:48]
            direction = str(read_data.get("direction") or "").strip()[:48]
            if tone or cadence or emotion or direction:
                self._current_read = CurrentRead(
                    tone=tone or self._current_read.tone,
                    cadence=cadence or self._current_read.cadence,
                    emotion=emotion or self._current_read.emotion,
                    direction=direction or self._current_read.direction,
                    updated_at=cur,
                )
                self._save_locked()
            return CurrentRead.from_dict(self._current_read.to_dict())

    # ── LearnedPattern API ───────────────────────────────────────────────────

    def record_observation(
        self,
        category: str,
        key: str,
        description: str,
        evidence_quote: str,
        user_input: str,
        *,
        contradicts: bool = False,
        now_ts: float | None = None,
    ) -> LearnedPattern | None:
        """Record an attunement observation backed by a verified verbatim quote."""
        cat = (category or "").strip().lower()
        norm_key = _normalize_key(key)
        desc = (description or "").strip()[:180]
        quote = (evidence_quote or "").strip()[:200]
        if cat not in _VALID_CATEGORIES or not norm_key or not desc:
            return None
        if not verify_verbatim_quote(quote, user_input):
            logger.debug("[attunement] Rejected non-verbatim quote for %s:%s", cat, norm_key)
            return None

        cur = time.time() if now_ts is None else float(now_ts)
        pid = f"{cat}:{norm_key}"

        with self._lock:
            self._sync_from_disk_locked()
            pat = self._patterns.get(pid)
            if pat is None:
                pat = LearnedPattern(
                    id=pid,
                    category=cat,
                    key=norm_key,
                    description=desc,
                    maturity="immature",
                    evidence_count=0,
                    evidence_quotes=[],
                    contradiction_count=0,
                    first_seen_at=cur,
                    last_seen_at=cur,
                    last_addressed_at=0.0,
                )
                self._patterns[pid] = pat

            # Keep latest concise description for non-contradicting updates
            if not contradicts and desc:
                pat.description = desc

            if contradicts:
                pat.contradiction_count += 1
            else:
                if pat.maturity == "falsified":
                    # Falsified patterns do not resurrect automatically on one turn
                    self._save_locked()
                    return LearnedPattern.from_dict(pat.to_dict())
                pat.evidence_count += 1

            pat.last_seen_at = cur
            pat.evidence_quotes.append({"quote": quote, "ts": cur})
            if len(pat.evidence_quotes) > MAX_EVIDENCE_QUOTES:
                pat.evidence_quotes = pat.evidence_quotes[-MAX_EVIDENCE_QUOTES:]

            pat.maturity = _compute_maturity(
                pat.evidence_count,
                pat.contradiction_count,
                pat.maturity,
            )
            self._save_locked()
            return LearnedPattern.from_dict(pat.to_dict())

    def falsify_pattern(
        self,
        pattern_id: str,
        evidence_quote: str = "",
        user_input: str = "",
        *,
        now_ts: float | None = None,
    ) -> bool:
        """Explicitly mark a pattern as falsified (optionally attaching a quote)."""
        cur = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            self._sync_from_disk_locked()
            pat = self._patterns.get(pattern_id)
            if pat is None:
                return False
            pat.maturity = "falsified"
            pat.contradiction_count = max(pat.contradiction_count + 1, FALSIFIED_CONTRADICTION_THRESHOLD)
            pat.last_seen_at = cur
            if evidence_quote and user_input and verify_verbatim_quote(evidence_quote, user_input):
                pat.evidence_quotes.append({"quote": evidence_quote.strip()[:200], "ts": cur})
                pat.evidence_quotes = pat.evidence_quotes[-MAX_EVIDENCE_QUOTES:]
            self._save_locked()
            return True

    def get_patterns(
        self,
        *,
        maturity: str | None = None,
        category: str | None = None,
    ) -> list[LearnedPattern]:
        with self._lock:
            self._sync_from_disk_locked()
            out = []
            for p in self._patterns.values():
                if maturity and p.maturity != maturity:
                    continue
                if category and p.category != category:
                    continue
                copy = LearnedPattern.from_dict(p.to_dict())
                if copy is not None:
                    out.append(copy)
            out.sort(key=lambda x: (x.evidence_count, x.last_seen_at), reverse=True)
            return out

    def get_addressable_patterns(
        self,
        *,
        now_ts: float | None = None,
        cooldown_hours: float = ADDRESS_COOLDOWN_HOURS,
        limit: int = 3,
    ) -> list[LearnedPattern]:
        """Return ``known`` / ``forming`` patterns outside their address cooldown."""
        cur = time.time() if now_ts is None else float(now_ts)
        cooldown_sec = max(0.0, float(cooldown_hours)) * 3600.0
        with self._lock:
            self._sync_from_disk_locked()
            eligible: list[LearnedPattern] = []
            for p in self._patterns.values():
                if p.maturity not in ("known", "forming"):
                    continue
                if p.last_addressed_at > 0.0 and (cur - p.last_addressed_at) < cooldown_sec:
                    continue
                copy = LearnedPattern.from_dict(p.to_dict())
                if copy is not None:
                    eligible.append(copy)
            eligible.sort(
                key=lambda x: (x.maturity == "known", x.evidence_count, x.last_seen_at),
                reverse=True,
            )
            return eligible[: max(0, int(limit))]

    def mark_addressed(self, pattern_ids: list[str], *, now_ts: float | None = None) -> None:
        if not pattern_ids:
            return
        cur = time.time() if now_ts is None else float(now_ts)
        changed = False
        with self._lock:
            self._sync_from_disk_locked()
            for pid in pattern_ids:
                pat = self._patterns.get(pid)
                if pat is not None:
                    pat.last_addressed_at = cur
                    changed = True
            if changed:
                self._save_locked()

    # ── Prompt Integration & Sidecar Application ─────────────────────────────

    def build_attunement_directive(
        self,
        *,
        is_thai: bool = True,
        now_ts: float | None = None,
        max_patterns: int = 3,
    ) -> tuple[str, list[str]]:
        """Build a compact volatile prompt block + IDs of surfaced patterns."""
        cur = time.time() if now_ts is None else float(now_ts)
        read = self.get_current_read()
        patterns = self.get_addressable_patterns(now_ts=cur, limit=max_patterns)

        parts: list[str] = []
        if read.is_fresh(now_ts=cur):
            bits = [b for b in (read.tone, read.cadence, read.emotion, read.direction) if b]
            if bits:
                if is_thai:
                    parts.append(f"จังหวะ/อารมณ์ตอนนี้ของอีกฝ่าย: {', '.join(bits)}")
                else:
                    parts.append(f"Current read on them: {', '.join(bits)}")

        surfaced_ids: list[str] = []
        if patterns:
            pat_strs = []
            for p in patterns:
                surfaced_ids.append(p.id)
                tag = "รู้ใจ" if (is_thai and p.maturity == "known") else (
                    "เริ่มจับสังเกตได้" if is_thai else ("known" if p.maturity == "known" else "forming")
                )
                pat_strs.append(f"[{p.category}/{tag}] {p.description}")
            if is_thai:
                parts.append("นิสัยที่เรียนรู้มา: " + " | ".join(pat_strs))
            else:
                parts.append("Learned patterns: " + " | ".join(pat_strs))

        if not parts:
            return "", []

        if is_thai:
            header = "🧭 การอ่านใจและความเข้าใจนิสัย (ใช้ปรับจังหวะตอบอย่างเป็นธรรมชาติ อย่าพูดทวนเหมือนวิเคราะห์):"
        else:
            header = "🧭 Attunement (adapt naturally to their rhythm — never recite observations mechanically):"
        return header + "\n" + "\n".join(f"- {p}" for p in parts), surfaced_ids

    def apply_sidecar(
        self,
        parsed: Any,
        user_input: str,
        *,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Apply ``current_read`` and ``attunement_observations`` from TurnSidecarResult."""
        cur = time.time() if now_ts is None else float(now_ts)
        raw_read = getattr(parsed, "current_read", None) or {}
        if not raw_read and user_input:
            raw_read = infer_current_read(user_input)
        read = self.update_current_read(raw_read, now_ts=cur) if raw_read else self.get_current_read()

        recorded = 0
        rejected = 0
        raw_obs = getattr(parsed, "attunement_observations", None) or []
        for obs in raw_obs[:3]:
            if not isinstance(obs, dict):
                continue
            res = self.record_observation(
                category=str(obs.get("category") or ""),
                key=str(obs.get("key") or ""),
                description=str(obs.get("description") or ""),
                evidence_quote=str(obs.get("evidence_quote") or ""),
                user_input=user_input,
                contradicts=bool(obs.get("contradicts", False)),
                now_ts=cur,
            )
            if res is not None:
                recorded += 1
            else:
                rejected += 1

        return {
            "current_read": read.to_dict(),
            "recorded": recorded,
            "rejected": rejected,
        }


__all__ = [
    "ADDRESS_COOLDOWN_HOURS",
    "ATTUNEMENT_CATEGORIES",
    "AttunementStore",
    "CurrentRead",
    "FALSIFIED_CONTRADICTION_THRESHOLD",
    "LearnedPattern",
    "MATURITY_FORMING_THRESHOLD",
    "MATURITY_KNOWN_THRESHOLD",
    "infer_current_read",
    "verify_verbatim_quote",
]
