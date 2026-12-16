"""
Pure-Function Body State & Influence Hints (5.1).

Computes physiological energy, temperature, and exhaustion strictly from
deterministic inputs (circadian clock, chat load, emotional load, absence)
with zero LLM calls and zero I/O, then maps mood + energy into pacing and
tone hints for prompt volatility, typing delays, and selfie expressions.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BodyState:
    energy: int           # 1..10
    temperature: int      # 1..9 (emotional/social warmth temperature)
    exhaustion: float     # 0.0..1.0
    state_label: str      # "energized" | "steady" | "tired" | "drained"


@dataclass(frozen=True)
class InfluenceHints:
    tone_bias: str                    # "neutral" | "warm" | "playful" | "tender" | "tired" | "guarded"
    voice_register: str               # "normal" | "soft" | "upbeat" | "brief"
    suggested_length_multiplier: float  # 0.45..1.35
    typing_pace_multiplier: float       # 0.75..1.80
    selfie_expression_hint: str


def _circadian_base_energy(local_hour: int) -> float:
    h = int(local_hour) % 24
    if 1 <= h < 7:
        return 3.5
    if 7 <= h < 12:
        return 8.5
    if 12 <= h < 18:
        return 7.5
    if 18 <= h < 23:
        return 6.5
    return 5.0


def compute_body_state(
    *,
    conversation_minutes: float = 0.0,
    recent_word_count: int = 0,
    emotional_load: float = 0.0,
    absence_hours: float = 0.0,
    local_hour: int = 12,
) -> BodyState:
    """Compute physiological BodyState purely from deterministic inputs."""
    base = _circadian_base_energy(local_hour)

    mins = max(0.0, float(conversation_minutes))
    words = max(0, int(recent_word_count))
    emo_load = max(0.0, min(1.0, float(emotional_load)))
    abs_hrs = max(0.0, float(absence_hours))

    # Drain factors
    duration_drain = min(3.2, mins / 45.0)
    word_drain = min(2.2, words / 700.0)
    emotion_drain = emo_load * 2.6

    # Rest recovery from brief/moderate absence (2h-12h rest boosts energy modestly)
    recovery = 0.0
    if abs_hrs >= 2.0:
        recovery = min(2.0, (abs_hrs - 1.5) * 0.25)

    raw_energy = base - duration_drain - word_drain - emotion_drain + recovery
    energy = max(1, min(10, int(round(raw_energy))))

    # Emotional/social warmth temperature (1..9) drops when emotionally strained or exhausted
    raw_temp = 6.0 + recovery * 0.4 - emo_load * 2.5 - (1.2 if energy <= 2 else 0.0)
    temperature = max(1, min(9, int(round(raw_temp))))

    exhaustion = round(max(0.0, min(1.0, 1.0 - (raw_energy - 1.0) / 9.0)), 3)

    if energy >= 8:
        label = "energized"
    elif energy >= 5:
        label = "steady"
    elif energy >= 3:
        label = "tired"
    else:
        label = "drained"

    return BodyState(
        energy=energy,
        temperature=temperature,
        exhaustion=exhaustion,
        state_label=label,
    )


def compute_influence_hints(
    emotions: dict[str, float],
    body: BodyState,
    *,
    conflict_status: str = "none",
) -> InfluenceHints:
    """Map EmotionalState values + BodyState into tone, pacing, and selfie hints."""
    hurt = float(emotions.get("hurt", 0.0))
    annoyed = float(emotions.get("annoyed", 0.0))
    lonely = float(emotions.get("lonely", 0.0))
    sad = float(emotions.get("sad", 0.0))
    anxious = float(emotions.get("anxious", 0.0))
    happy = float(emotions.get("happy", 0.0))
    playful = float(emotions.get("playful", 0.0))
    shy = float(emotions.get("shy", 0.0))
    warmth = float(emotions.get("warmth", 0.35))

    in_conflict = conflict_status in ("rupture", "tension") or max(hurt, annoyed) >= 0.45

    if in_conflict:
        return InfluenceHints(
            tone_bias="guarded",
            voice_register="brief",
            suggested_length_multiplier=0.58 if conflict_status == "rupture" else 0.70,
            typing_pace_multiplier=1.35,
            selfie_expression_hint="slightly subdued pout, candid thoughtful gaze away from camera",
        )

    if body.energy <= 3:
        return InfluenceHints(
            tone_bias="tired",
            voice_register="soft",
            suggested_length_multiplier=0.68,
            typing_pace_multiplier=1.40,
            selfie_expression_hint="sleepy cozy expression, soft half-smile",
        )

    if lonely >= 0.45 or sad >= 0.45:
        return InfluenceHints(
            tone_bias="tender",
            voice_register="soft",
            suggested_length_multiplier=0.90,
            typing_pace_multiplier=1.15,
            selfie_expression_hint="gentle wistful look with a soft warm smile",
        )

    if anxious >= 0.45:
        return InfluenceHints(
            tone_bias="tender",
            voice_register="soft",
            suggested_length_multiplier=0.85,
            typing_pace_multiplier=1.15,
            selfie_expression_hint="soft reassuring expression",
        )

    if shy >= 0.40:
        return InfluenceHints(
            tone_bias="warm",
            voice_register="soft",
            suggested_length_multiplier=0.85,
            typing_pace_multiplier=1.05,
            selfie_expression_hint="shy warm smile, slightly averted gaze",
        )

    if max(happy, playful) >= 0.55 and body.energy >= 6:
        return InfluenceHints(
            tone_bias="playful" if playful >= happy else "warm",
            voice_register="upbeat",
            suggested_length_multiplier=1.10,
            typing_pace_multiplier=0.85,
            selfie_expression_hint="bright natural smile, relaxed playful vibe",
        )

    if warmth >= 0.65:
        return InfluenceHints(
            tone_bias="warm",
            voice_register="normal",
            suggested_length_multiplier=1.0,
            typing_pace_multiplier=0.95,
            selfie_expression_hint="gentle warm affectionate smile",
        )

    return InfluenceHints(
        tone_bias="neutral",
        voice_register="normal",
        suggested_length_multiplier=1.0,
        typing_pace_multiplier=1.0,
        selfie_expression_hint="",
    )


def format_physiology_directive(
    body: BodyState,
    hints: InfluenceHints,
    dominant: tuple[str, float],
    *,
    is_thai: bool = False,
) -> str:
    """Build a compact volatile block ONLY when physiology or emotion deviates from steady neutral."""
    dom_name, dom_val = dominant
    if dom_val < 0.25 and body.energy >= 5 and hints.tone_bias == "neutral":
        return ""

    parts: list[str] = []
    if is_thai:
        if dom_name != "calm" and dom_val >= 0.25:
            parts.append(f"อารมณ์ค้างตอนนี้: {dom_name} ({dom_val:.2f})")
        if body.energy <= 4:
            parts.append(f"พลังงานร่างกายต่ำ ({body.energy}/10 — {body.state_label})")
        parts.append(f"น้ำเสียง: {hints.tone_bias}/{hints.voice_register} (สัดส่วนความยาว ~{hints.suggested_length_multiplier:.2f}x)")
        return (
            "🫧 สภาพอารมณ์และพลังงานตอนนี้: "
            + " · ".join(parts)
            + " — ให้สะท้อนผ่านน้ำเสียงและความสั้น-ยาวอย่างเป็นธรรมชาติ ห้ามพูดตัวเลขหรือสถานะระบบออกมาตรงๆ"
        )

    if dom_name != "calm" and dom_val >= 0.25:
        parts.append(f"lingering mood: {dom_name} ({dom_val:.2f})")
    if body.energy <= 4:
        parts.append(f"low energy ({body.energy}/10, {body.state_label})")
    parts.append(f"tone={hints.tone_bias}, length~{hints.suggested_length_multiplier:.2f}x")
    return (
        "🫧 Inner state right now: "
        + " · ".join(parts)
        + " — let it naturally tint your pacing and reply length without ever mentioning scores or internal states."
    )


__all__ = [
    "BodyState",
    "InfluenceHints",
    "compute_body_state",
    "compute_influence_hints",
    "format_physiology_directive",
]
