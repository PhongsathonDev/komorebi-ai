"""
Unified Post-Turn Sidecar — single-call extraction after each chat turn.

Replaces multiple separate post-turn LLM analyses with one structured JSON call
that extracts:
  - sentiment, intensity, topic, summary, follow_up (for EmotionalGraph / Timeline)
  - companion_facts (things the companion just revealed/improvised about themselves)
  - extensible signals (distress_target, conflict_signal, follow_up_hint)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"[^a-z0-9_]+")

_VALID_COMPANION_EMOTIONS = frozenset({
    "warmth", "happy", "playful", "shy", "lonely", "sad", "hurt", "annoyed", "anxious",
})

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
  "user_advice_given": false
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
"""


def _normalize_fact_key(raw_key: str) -> str:
    slug = _KEY_RE.sub("_", (raw_key or "").strip().lower()).strip("_")
    return slug[:64]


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

        try:
            intensity = float(data.get("intensity", 0.0))
        except (TypeError, ValueError):
            intensity = 0.0
        intensity = max(0.0, min(1.0, intensity))

        topic = str(data.get("topic", "general") or "general").strip()[:50] or "general"
        summary = str(data.get("summary", "") or "").strip()[:120]
        follow_up = bool(data.get("follow_up", False))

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

        conflict_signal = bool(data.get("conflict_signal", False))
        conflict_reason = str(data.get("conflict_reason", "") or "").strip()[:120]
        try:
            conflict_severity = int(data.get("conflict_severity", 0) or 0)
        except (TypeError, ValueError):
            conflict_severity = 0
        conflict_severity = max(0, min(3, conflict_severity))
        if conflict_signal and conflict_severity == 0:
            conflict_severity = 1
        repair_signal = bool(data.get("repair_signal", False))
        raw_emo = str(data.get("companion_emotion", "") or "").strip().lower()
        companion_emotion = raw_emo if raw_emo in _VALID_COMPANION_EMOTIONS else ""
        confession_signal = bool(data.get("confession_signal", False))
        follow_up_hint = str(data.get("follow_up_hint", "") or "").strip()[:160]
        arc_update = str(data.get("arc_update", "") or "").strip()[:200]
        user_advice_given = bool(data.get("user_advice_given", False))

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
        )

    @classmethod
    def analyze(
        cls,
        provider: Any,
        user_input: str,
        assistant_reply: str,
    ) -> TurnSidecarResult | None:
        """Run the unified post-turn sidecar on *provider*.

        Returns None when *provider* or *user_input* is missing, or when the
        LLM call fails, so callers skip persisting bogus neutral events.
        """
        if provider is None or not user_input:
            return None
        messages = [
            {"role": "system", "content": cls.SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"User: {user_input[:1500]}\nAssistant: {(assistant_reply or '')[:800]}",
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
