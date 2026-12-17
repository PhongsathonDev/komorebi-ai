"""
Unified Post-Turn Sidecar — single-call extraction after each chat turn.

Replaces multiple separate post-turn LLM analyses with one structured JSON call
that extracts:
  - sentiment, intensity, topic, summary, follow_up (for EmotionalGraph / Timeline)
  - companion_facts (things the companion just revealed/improvised about themselves)
  - extensible signals (distress_target, conflict_signal, follow_up_hint)
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"[^a-z0-9_]+")

_VALID_COMPANION_EMOTIONS = frozenset({
    "warmth", "happy", "playful", "shy", "lonely", "sad", "hurt", "annoyed", "anxious",
})
_VALID_ATTUNEMENT_CATEGORIES = frozenset({
    "tone", "cadence", "topic_affinity", "response_shape", "relational",
})
_VALID_ARC_ACTIONS = frozenset({"open", "update", "close"})
_VALID_ARC_OWNERS = frozenset({"user", "relationship"})
_VALID_MICRO_FOLLOWUP_KINDS = frozenset({"appointment", "health", "craving", "event"})

_SIDECAR_SYSTEM_PROMPT = """\
You are a unified post-turn analysis sidecar for an AI companion chat.
Given the latest user message and the assistant's reply, extract structured
metadata as valid JSON ONLY (no markdown, no explanation).

Return:
{
  "sentiment": "positive" | "negative" | "neutral",
  "intensity": 0.0-1.0,
  "topic": "short topic label (1-3 words)",
  "summary": "one-sentence event summary (max 15 words)",
  "follow_up": true | false,
  "companion_facts": [
    {"key": "snake_case_key", "value": "concise fact the assistant just stated about themselves"}
  ],
  "distress_target": "none" | "external" | "companion",
  "conflict_signal": true | false,
  "conflict_reason": "",
  "conflict_severity": 0,
  "repair_signal": false,
  "companion_emotion": "",
  "confession_signal": true | false,
  "follow_up_hint": "",
  "arc_update": "",
  "user_advice_given": false,
  "current_read": {"tone": "", "cadence": "", "emotion": "", "direction": ""},
  "attunement_observations": [],
  "narrative_arc": {},
  "crystallization_candidate": {},
  "micro_followup": {},
  "couple_culture": {},
  "today_state_claims": []
}

Rules:
- sentiment/intensity reflect the USER's emotional tone (0=flat, 1=extreme).
- follow_up is true if an open question or unresolved thread remains.
- companion_facts: ONLY include new personal facts, preferences, dislikes, habits,
  or minor mishaps that the ASSISTANT explicitly claimed about THEMSELVES in their
  reply (e.g. "dislikes coriander", "spilled coffee this morning"). Return [] if none.
- distress_target: "external" if the user is venting about work/life/others/fatigue,
  "companion" if the user is upset at, blaming, or hurting the companion directly,
  otherwise "none".
- conflict_signal: true only if there is tension/conflict between user and companion.
- conflict_reason: short reason when conflict_signal is true (e.g. broken promise,
  dismissive reply, harsh words), otherwise "".
- conflict_severity: integer 0-3 (0=none, 1=mild pout/hurt, 2=moderate tension, 3=serious hurt).
- repair_signal: true when the user sincerely apologizes, validates hurt, or makes up.
- companion_emotion: "" or one of warmth/happy/playful/shy/lonely/sad/hurt/annoyed/anxious
  reflecting what the companion is feeling after this turn.
- confession_signal: true ONLY if the user and companion mutually agree to date / become
  boyfriend-girlfriend (e.g. "เป็นแฟนกันนะ" + accepted). Return false if rejected or joking.
- arc_update: brief progress note (max 15 words) ONLY if the assistant progressed or resolved
  their own ongoing personal project/storyline this turn, otherwise "".
- user_advice_given: true if the user gave concrete advice/suggestion about the companion's own
  ongoing personal task or dilemma, otherwise false.
- current_read: brief read of the user RIGHT NOW:
  tone (e.g. warm/tired/guarded/playful/anxious/neutral),
  cadence (short_burst/steady/long_vent/sparse),
  emotion (primary user feeling in 1-2 words),
  direction (opening_up/seeking_comfort/bantering/venting/pulling_back/sharing_news).
- attunement_observations: max 3 objects ONLY when there is concrete evidence in the user's message:
  {"category": "tone"|"cadence"|"topic_affinity"|"response_shape"|"relational",
   "key": "snake_case_pattern_key", "description": "concise habit/preference",
   "evidence_quote": "EXACT verbatim substring copied from User message", "contradicts": false}.
  NEVER invent or paraphrase evidence_quote — copy an exact substring from the user message or omit.
- narrative_arc: {} unless a meaningful ongoing USER or RELATIONSHIP storyline opened, progressed,
  or resolved/closed this turn (e.g. job interview, big project, exam, trip, conflict resolution):
  {"action": "open"|"update"|"close", "owner": "user"|"relationship", "title": "short arc title",
   "note": "brief update", "outcome": "brief final outcome if action=close else ''"}.
- crystallization_candidate: {} on normal turns. ONLY populate for a genuinely rare, relationship-defining
  moment (confession, deep vulnerability, major reconciliation, life milestone):
  {"moment": "concise description", "why_it_matters": "relational significance", "resonance": 0.0-1.0}.
- micro_followup: {} on normal turns. Populate ONLY when the user mentions a concrete short-term appointment,
  symptom/health discomfort, craving, or upcoming small event worth checking back on later (e.g. dentist
  tomorrow, back pain/headache, craving mango sticky rice, presentation later today):
  {"kind": "appointment"|"health"|"craving"|"event", "label": "short label", "check_in_hours": 1-168, "note": "brief context"}.
- couple_culture: {} on normal turns. Populate ONLY when a genuine inside joke, mutual nickname,
  a new shortened/pet nickname used for the user or companion, or a recurring couple ritual emerges
  or is used on this turn:
  {"inside_joke": {"phrase": "short memorable phrase", "context": "why it's funny"},
   "user_nickname": "pet name user wants or emerged",
   "companion_nickname": "new shortened name, diminutive, or pet nickname the user just called the companion (e.g. calling 'Inoue Shiori' 'โอริ' or 'Ori'; leave empty if they used her normal full/first name)",
   "ritual": {"name": "short ritual name", "days_of_week": ["fri"], "hour": 21, "prompt_hint": "how to bring it up"}}.
- today_state_claims: list of short strings (max 5 items, each <= 80 chars) ONLY for
  concrete daily routines or self-state claims the ASSISTANT just stated about themselves
  TODAY in their reply (e.g. "อาบน้ำเสร็จแล้ว", "บอกว่าจะเข้านอนแล้ว",
  "วันนี้ไม่ได้ออกไปไหน", "กินข้าวเที่ยงกับเพื่อนแล้ว", "finished showering",
  "said I'm going to sleep now"). Return [] if none.
"""


def _normalize_fact_key(raw_key: str) -> str:
    slug = _KEY_RE.sub("_", (raw_key or "").strip().lower()).strip("_")
    return slug[:64]


def _parse_bool(raw: Any, default: bool = False) -> bool:
    """Parse boolean defensively so string 'false'/'0'/'no' never coerce to True."""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and not math.isfinite(raw):
            return default
        return raw != 0
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("true", "1", "yes", "y", "on"):
            return True
        if val in ("false", "0", "no", "n", "off", "", "null", "none"):
            return False
        return default
    return bool(raw)


def _parse_float(raw: Any, default: float, *, lo: float, hi: float) -> float:
    """Parse finite float clamped to [lo, hi], falling back to *default* on NaN/Inf/error."""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(lo, min(hi, val))


def _parse_int(raw: Any, default: int, *, lo: int, hi: int) -> int:
    """Parse finite int (tolerating '2.0') clamped to [lo, hi]."""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        fval = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(fval):
        return default
    return max(lo, min(hi, int(fval)))


@dataclass
class TurnSidecarResult:
    """Structured output of the unified post-turn analysis sidecar."""

    sentiment: str = "neutral"
    intensity: float = 0.0
    topic: str = "general"
    summary: str = ""
    follow_up: bool = False
    companion_facts: list[dict[str, str]] = field(default_factory=list)
    distress_target: str = "none"
    conflict_signal: bool = False
    conflict_reason: str = ""
    conflict_severity: int = 0
    repair_signal: bool = False
    companion_emotion: str = ""
    confession_signal: bool = False
    follow_up_hint: str = ""
    arc_update: str = ""
    user_advice_given: bool = False
    current_read: dict[str, str] = field(default_factory=dict)
    attunement_observations: list[dict[str, Any]] = field(default_factory=list)
    narrative_arc: dict[str, str] = field(default_factory=dict)
    crystallization_candidate: dict[str, Any] = field(default_factory=dict)
    micro_followup: dict[str, Any] = field(default_factory=dict)
    couple_culture: dict[str, Any] = field(default_factory=dict)
    today_state_claims: list[str] = field(default_factory=list)

    @property
    def sentiment_target(self) -> str:
        """Normalized sentiment target: 'companion', 'external', or 'none'."""
        t = (self.distress_target or "none").lower()
        if t in ("companion", "relationship"):
            return "companion"
        if t == "external":
            return "external"
        return "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentiment": self.sentiment,
            "intensity": self.intensity,
            "topic": self.topic,
            "summary": self.summary,
            "follow_up": self.follow_up,
            "companion_facts": list(self.companion_facts),
            "distress_target": self.distress_target,
            "conflict_signal": self.conflict_signal,
            "conflict_reason": self.conflict_reason,
            "conflict_severity": self.conflict_severity,
            "repair_signal": self.repair_signal,
            "companion_emotion": self.companion_emotion,
            "confession_signal": self.confession_signal,
            "follow_up_hint": self.follow_up_hint,
            "arc_update": self.arc_update,
            "user_advice_given": self.user_advice_given,
            "current_read": dict(self.current_read),
            "attunement_observations": [dict(o) for o in self.attunement_observations],
            "narrative_arc": dict(self.narrative_arc),
            "crystallization_candidate": dict(self.crystallization_candidate),
            "micro_followup": dict(self.micro_followup),
            "couple_culture": dict(self.couple_culture),
            "today_state_claims": list(self.today_state_claims),
        }


class TurnSidecar:
    """Single-call post-turn extractor for emotion, timeline, and self-facts."""

    SYSTEM_PROMPT = _SIDECAR_SYSTEM_PROMPT

    @staticmethod
    def parse(raw: str) -> TurnSidecarResult:
        """Parse JSON from LLM output with safe neutral fallbacks."""
        text = (raw or "").strip()
        if text.startswith("```"):
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                text = text[start : end + 1]
        elif not text.startswith("{"):
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                text = text[start : end + 1]

        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            logger.debug("[TurnSidecar] Failed to parse JSON: %s", (raw or "")[:200])
            return TurnSidecarResult()

        if not isinstance(data, dict):
            return TurnSidecarResult()

        sentiment = str(data.get("sentiment", "neutral")).lower()
        if sentiment not in ("positive", "negative", "neutral"):
            sentiment = "neutral"

        intensity = _parse_float(data.get("intensity", 0.0), 0.0, lo=0.0, hi=1.0)

        topic = str(data.get("topic", "general") or "general").strip()[:50] or "general"
        summary = str(data.get("summary", "") or "").strip()[:120]
        follow_up = _parse_bool(data.get("follow_up"), False)

        raw_facts = data.get("companion_facts") or []
        facts: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        if isinstance(raw_facts, list):
            for entry in raw_facts[:8]:
                if not isinstance(entry, dict):
                    continue
                key = _normalize_fact_key(str(entry.get("key", "")))
                val = str(entry.get("value", "") or "").strip()[:240]
                if key and val and key not in seen_keys:
                    seen_keys.add(key)
                    facts.append({"key": key, "value": val})

        distress_target = str(data.get("distress_target", "none")).lower()
        if distress_target == "relationship":
            distress_target = "companion"
        elif distress_target not in ("none", "external", "companion"):
            distress_target = "none"

        conflict_signal = _parse_bool(data.get("conflict_signal"), False)
        conflict_reason = str(data.get("conflict_reason", "") or "").strip()[:120]
        conflict_severity = _parse_int(data.get("conflict_severity"), 0, lo=0, hi=3)
        if conflict_signal and conflict_severity == 0:
            conflict_severity = 1
        repair_signal = _parse_bool(data.get("repair_signal"), False)
        raw_emo = str(data.get("companion_emotion", "") or "").strip().lower()
        companion_emotion = raw_emo if raw_emo in _VALID_COMPANION_EMOTIONS else ""
        confession_signal = _parse_bool(data.get("confession_signal"), False)
        follow_up_hint = str(data.get("follow_up_hint", "") or "").strip()[:160]
        arc_update = str(data.get("arc_update", "") or "").strip()[:200]
        user_advice_given = _parse_bool(data.get("user_advice_given"), False)

        # 7.1 CurrentRead
        raw_read = data.get("current_read")
        current_read: dict[str, str] = {}
        if isinstance(raw_read, dict):
            for rk in ("tone", "cadence", "emotion", "direction"):
                rv = str(raw_read.get(rk, "") or "").strip()[:48]
                if rv:
                    current_read[rk] = rv

        # 7.1 Attunement observations (verbatim quote validated later by AttunementStore)
        raw_obs = data.get("attunement_observations") or []
        attunement_observations: list[dict[str, Any]] = []
        if isinstance(raw_obs, list):
            for item in raw_obs[:3]:
                if not isinstance(item, dict):
                    continue
                cat = str(item.get("category", "") or "").strip().lower()
                key = _normalize_fact_key(str(item.get("key", "")))
                desc = str(item.get("description", "") or "").strip()[:180]
                quote = str(item.get("evidence_quote", "") or "").strip()[:200]
                if cat in _VALID_ATTUNEMENT_CATEGORIES and key and desc and quote:
                    attunement_observations.append({
                        "category": cat,
                        "key": key,
                        "description": desc,
                        "evidence_quote": quote,
                        "contradicts": _parse_bool(item.get("contradicts"), False),
                    })

        # 7.2 Narrative arc update
        raw_arc = data.get("narrative_arc")
        narrative_arc: dict[str, str] = {}
        if isinstance(raw_arc, dict):
            action = str(raw_arc.get("action", "") or "").strip().lower()
            title = str(raw_arc.get("title", "") or "").strip()[:120]
            if action in _VALID_ARC_ACTIONS and title:
                owner = str(raw_arc.get("owner", "user") or "user").strip().lower()
                if owner not in _VALID_ARC_OWNERS:
                    owner = "user"
                narrative_arc = {
                    "action": action,
                    "owner": owner,
                    "title": title,
                    "note": str(raw_arc.get("note", "") or "").strip()[:200],
                    "outcome": str(raw_arc.get("outcome", "") or "").strip()[:200],
                }

        # 7.3 Soul crystallization candidate
        raw_crys = data.get("crystallization_candidate")
        crystallization_candidate: dict[str, Any] = {}
        if isinstance(raw_crys, dict):
            moment = str(raw_crys.get("moment", "") or "").strip()[:220]
            why = str(raw_crys.get("why_it_matters", "") or "").strip()[:240]
            res = _parse_float(raw_crys.get("resonance"), 0.0, lo=0.0, hi=1.0)
            if moment and why and res > 0.0:
                crystallization_candidate = {
                    "moment": moment,
                    "why_it_matters": why,
                    "resonance": round(res, 3),
                }

        # 8.1 Micro follow-up event/symptom/craving
        raw_mf = data.get("micro_followup")
        micro_followup: dict[str, Any] = {}
        if isinstance(raw_mf, dict):
            mf_label = str(raw_mf.get("label", "") or "").strip()[:120]
            mf_kind = str(raw_mf.get("kind", "event") or "event").strip().lower()
            if mf_kind not in _VALID_MICRO_FOLLOWUP_KINDS:
                mf_kind = "event"
            mf_hours = _parse_float(raw_mf.get("check_in_hours"), 12.0, lo=1.0, hi=168.0)
            mf_note = str(raw_mf.get("note", "") or "").strip()[:200]
            if mf_label:
                micro_followup = {
                    "kind": mf_kind,
                    "label": mf_label,
                    "check_in_hours": mf_hours,
                    "note": mf_note,
                }

        # 8.2 Couple culture (inside jokes, nicknames, rituals)
        raw_cc = data.get("couple_culture")
        couple_culture: dict[str, Any] = {}
        if isinstance(raw_cc, dict):
            raw_joke = raw_cc.get("inside_joke")
            if isinstance(raw_joke, dict):
                phrase = str(raw_joke.get("phrase", "") or "").strip()[:100]
                ctx = str(raw_joke.get("context", "") or "").strip()[:180]
                if phrase:
                    couple_culture["inside_joke"] = {"phrase": phrase, "context": ctx}
            u_nick = str(raw_cc.get("user_nickname", "") or "").strip()[:48]
            c_nick = str(raw_cc.get("companion_nickname", "") or "").strip()[:48]
            if u_nick:
                couple_culture["user_nickname"] = u_nick
            if c_nick:
                couple_culture["companion_nickname"] = c_nick
            raw_rit = raw_cc.get("ritual")
            if isinstance(raw_rit, dict):
                r_name = str(raw_rit.get("name", "") or "").strip()[:80]
                r_hint = str(raw_rit.get("prompt_hint", "") or "").strip()[:200]
                if r_name and r_hint:
                    days_val = raw_rit.get("days_of_week")
                    r_hour = _parse_int(raw_rit.get("hour"), 21, lo=0, hi=23)
                    couple_culture["ritual"] = {
                        "name": r_name,
                        "days_of_week": days_val if days_val is not None else [0, 1, 2, 3, 4, 5, 6],
                        "hour": r_hour,
                        "prompt_hint": r_hint,
                    }

        # 9.3 Today's Self-State Ledger claims
        raw_claims = data.get("today_state_claims") or []
        today_state_claims: list[str] = []
        seen_claims: set[str] = set()
        if isinstance(raw_claims, list):
            for item in raw_claims[:8]:
                if not isinstance(item, (str, int, float)) or isinstance(item, bool):
                    continue
                claim = re.sub(r"\s+", " ", str(item).strip())[:100]
                if claim and claim.lower() not in seen_claims:
                    seen_claims.add(claim.lower())
                    today_state_claims.append(claim)

        return TurnSidecarResult(
            sentiment=sentiment,
            intensity=intensity,
            topic=topic,
            summary=summary,
            follow_up=follow_up,
            companion_facts=facts,
            distress_target=distress_target,
            conflict_signal=conflict_signal,
            conflict_reason=conflict_reason,
            conflict_severity=conflict_severity,
            repair_signal=repair_signal,
            companion_emotion=companion_emotion,
            confession_signal=confession_signal,
            follow_up_hint=follow_up_hint,
            arc_update=arc_update,
            user_advice_given=user_advice_given,
            current_read=current_read,
            attunement_observations=attunement_observations,
            narrative_arc=narrative_arc,
            crystallization_candidate=crystallization_candidate,
            micro_followup=micro_followup,
            couple_culture=couple_culture,
            today_state_claims=today_state_claims,
        )

    @classmethod
    def analyze(
        cls,
        provider: Any,
        user_input: str,
        assistant_reply: str,
        *,
        companion_name: str = "",
    ) -> TurnSidecarResult | None:
        """Run the unified post-turn sidecar on *provider*.

        Returns None when *provider* or *user_input* is missing, or when the
        LLM call fails, so callers skip persisting bogus neutral events.
        """
        if provider is None or not user_input:
            return None
        name_line = f"Companion name: {companion_name.strip()[:60]}\n" if companion_name and companion_name.strip() else ""
        messages = [
            {"role": "system", "content": cls.SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"{name_line}User: {user_input[:1500]}\nAssistant: {(assistant_reply or '')[:800]}",
            },
        ]
        try:
            resp = provider.chat(messages=messages, tools=[])
            msg = resp.choices[0].message
            raw = (msg.content or "") if msg else ""
            return cls.parse(raw)
        except Exception:
            logger.debug("[TurnSidecar] Sidecar call failed (non-fatal)", exc_info=True)
            return None


__all__ = ["TurnSidecar", "TurnSidecarResult"]
