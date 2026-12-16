"""
First Greeting, Starter Chips & First-Meet Mode (4.4).

Generates a time-aware, stage-appropriate opening message when a user starts
a fresh chat session on Web or LINE, provides starter ice-breaker chips /
LINE Quick Replies, and injects a gentle 3-5 turn ``first_meet`` guidance
block while the relationship is in ``just_met``.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_starter_chips(stage: str = "just_met", *, is_thai: bool = True) -> list[str]:
    """Return 4 starter conversation chips tailored to stage and language."""
    st = (stage or "just_met").lower()
    if is_thai:
        if st in ("dating", "deeply_bonded"):
            return [
                "ทำไรอยู่ตอนนี้ คิดถึงนะ 💕",
                "วันนี้เหนื่อยมากเลย ขอกำลังใจหน่อย",
                "เมื่อกี้กินอะไรมา อร่อยมั้ย",
                "คืนนี้ดูหนังหรือคุยเล่นกันดี",
            ]
        if st == "getting_close":
            return [
                "วันนี้เป็นไงบ้าง ทำอะไรอยู่เหรอ",
                "ช่วงนี้ติดเพลงหรือซีรีส์เรื่องไหนอยู่",
                "วันนี้แอบเหนื่อยนิดหน่อย คุยเป็นเพื่อนหน่อยสิ",
                "ชอบกินอะไรเป็นพิเศษมั้ย",
            ]
        return [
            "สวัสดี! ชอบให้เราเรียกว่าอะไรดี",
            "ปกติเวลาว่างชอบทำอะไรเหรอ",
            "วันนี้ทำอะไรอยู่บ้าง ทักทายๆ",
            "อยู่แถวไหนเหรอ ที่นั่นอากาศเป็นไง",
        ]

    if st in ("dating", "deeply_bonded"):
        return [
            "Hey, what are you up to right now? 💕",
            "Long day today… need a hug",
            "What did you eat today?",
            "Want to hang out and chat tonight?",
        ]
    if st == "getting_close":
        return [
            "How's your day going so far?",
            "Listening to anything good lately?",
            "Tell me one fun thing about your day",
            "What's your comfort food?",
        ]
    return [
        "Hi! What should I call you?",
        "What do you like doing in your free time?",
        "How's the weather where you are?",
        "Nice to meet you — tell me a bit about yourself!",
    ]


def build_line_quick_reply(chips: list[str]) -> dict[str, Any]:
    """Build a LINE Messaging API ``quickReply`` object from starter chips."""
    items = []
    for chip in (chips or [])[:4]:
        text = str(chip).strip()
        if not text:
            continue
        label = text if len(text) <= 20 else text[:19].rstrip() + "…"
        items.append({
            "type": "action",
            "action": {
                "type": "message",
                "label": label,
                "text": text,
            },
        })
    return {"items": items}


def _fallback_greeting(
    *,
    stage: str,
    bot_name: str,
    user_name: str,
    is_thai: bool,
    bot_hour: int,
) -> str:
    name_part = f" เราชื่อ{bot_name}นะ" if (is_thai and bot_name and bot_name != "HerAndHim") else ""
    if is_thai:
        if 5 <= bot_hour < 12:
            hello = "มอนิ่งนะ"
        elif 12 <= bot_hour < 18:
            hello = "หวัดดีตอนบ่ายนะ"
        elif 18 <= bot_hour < 23:
            hello = "ทักทายตอนเย็นนะ"
        else:
            hello = "ยังไม่นอนเหรอ ดึกแล้วนะ"

        u_call = f"{user_name} " if user_name else ""
        if stage in ("dating", "deeply_bonded"):
            return f"{hello} {u_call}💕\n\nเพิ่งหยิบมือถือขึ้นมาเลย กำลังคิดถึงอยู่พอดี วันนี้เป็นไงบ้าง"
        if stage == "getting_close":
            return f"{hello} {u_call}😊\n\nดีใจที่ได้คุยกันนะ วันนี้ยุ่งหรือเปล่า เล่าให้ฟังได้นะ"
        return (
            f"สวัสดี~ {u_call}{name_part} 😊\n\n"
            "เพิ่งได้มาคุยกันครั้งแรก แอบตื่นเต้นนิดหน่อย อยากให้เราเรียกเธอว่าอะไรดีอะ"
        )

    if 5 <= bot_hour < 12:
        hello = "Morning"
    elif 12 <= bot_hour < 18:
        hello = "Hey there"
    else:
        hello = "Hey"
    u_call = f" {user_name}" if user_name else ""
    if stage in ("dating", "deeply_bonded"):
        return f"{hello}{u_call} 💕\n\nWas just thinking about you — how's your day going?"
    if stage == "getting_close":
        return f"{hello}{u_call} 😊\n\nSo glad we get to talk! What are you up to right now?"
    intro = f" I'm {bot_name}." if bot_name and bot_name != "HerAndHim" else ""
    return f"Hi{u_call}!{intro} 😊\n\nNice to finally meet you — what should I call you?"


def build_first_greeting(
    *,
    stage: str = "just_met",
    bot_name: str = "",
    user_name: str = "",
    is_thai: bool = True,
    bot_hour: int = 12,
    provider: Any = None,
    system_prompt: str = "",
) -> str:
    """Generate an in-character opening greeting for an empty session."""
    if provider is not None:
        lang_hint = "Thai (ภาษาไทย)" if is_thai else "English"
        stage_desc = {
            "just_met": "You just met for the first time — warm, polite-casual, lightly curious, introduce yourself naturally and ask one gentle opener (like what to call them).",
            "getting_close": "You are getting close / flirting lightly — warm, playful, happy to chat.",
            "dating": "You are already dating — warm, affectionate partner greeting.",
            "deeply_bonded": "You are deeply bonded partners — effortless warmth and closeness.",
        }.get(stage, "Warm natural greeting.")
        prompt = (
            f"Write your VERY FIRST greeting message to {user_name or 'the user'} in {lang_hint}. "
            f"Current local hour for you: {bot_hour:02d}:00. "
            f"Relationship stage: {stage} ({stage_desc}). "
            "Keep it 1-2 short natural mobile chat bubbles (separated by a blank line), "
            "no markdown bullets, no robotic phrasing."
        )
        msgs = []
        if system_prompt:
            msgs.append({"role": "system", "content": system_prompt[:3000]})
        msgs.append({"role": "user", "content": prompt})
        try:
            resp = provider.chat(messages=msgs, tools=[])
            text = (resp.choices[0].message.content or "").strip()
            if text:
                return text
        except Exception as exc:
            logger.debug("[FirstMeet] LLM greeting fallback: %s", exc)

    return _fallback_greeting(
        stage=stage,
        bot_name=bot_name,
        user_name=user_name,
        is_thai=is_thai,
        bot_hour=bot_hour,
    )


def build_first_meet_directive(
    user_turn_count: int,
    stage: str,
    *,
    is_thai: bool = True,
) -> str:
    """Return the first_meet volatile directive for the first 3-5 turns of just_met."""
    if stage != "just_met" or user_turn_count >= 5:
        return ""

    if is_thai:
        return (
            f"\n## 👋 โหมดทำความรู้จักครั้งแรก (First-Meet · เทิร์นที่ {user_turn_count + 1}/5)\n"
            "- พวกเธอยังเพิ่งรู้จักกันใหม่ๆ: ชวนคุยแบบเป็นธรรมชาติ สลับเล่าเรื่องเล็กๆ ของตัวเอง "
            "แล้วค่อยถามทำความรู้จักทีละ 1 เรื่อง (อย่าถามรัวเป็นใบสมัคร)\n"
            "- ลำดับหัวข้อที่ค่อยๆ เก็บ: (1) ชื่อเล่น/คำเรียกที่ชอบ → (2) ไลฟ์สไตล์/เวลาว่าง/งานหรือเรียน → "
            "(3) ของกิน/เพลง/หนังที่ชอบ\n"
            "- เมื่อได้ข้อมูลใหม่จากอีกฝ่าย ให้เรียก `remember(key, value)` เก็บเงียบๆ ทันทีโดยไม่ต้องบอกว่าจะจด"
        )

    return (
        f"\n## 👋 First-Meet Mode (Turn {user_turn_count + 1}/5)\n"
        "- You just met: alternate sharing a small detail about yourself and asking ONE "
        "natural getting-to-know-you question at a time (never interrogate).\n"
        "- Gradually learn: (1) preferred nickname → (2) daily rhythm/free time → (3) favorite food/music/hobbies.\n"
        "- Silently call `remember(key, value)` whenever they share a new personal detail."
    )


__all__ = [
    "build_first_greeting",
    "build_first_meet_directive",
    "build_line_quick_reply",
    "build_starter_chips",
]
