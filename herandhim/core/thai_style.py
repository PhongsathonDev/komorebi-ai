"""
Thai Anti-AI-Slop & Natural Turn Rhythm (3.6).

Keeps Thai companion replies sounding like genuine mobile chat rather than
translated AI/therapist templates:
  - Detects consecutive question-ending assistant turns so the next turn
    reacts / shares / teases instead of interviewing the user.
  - Injects a concise volatile rhythm & anti-slop directive when chat language
    is Thai.
  - Applies a light, non-destructive post-process filter to remove robotic
    em-dashes and canned AI sign-off clichés.
"""

from __future__ import annotations

import re
from typing import Any

_THAI_Q_PARTICLES_RE = re.compile(
    r"(?:ไหม|มั้ย|รึเปล่า|หรือเปล่า|เหรอ|หรอ|ปะ|ป่ะ|ล่ะ|ยัง|อะไร|ยังไง|ที่ไหน|เมื่อไหร่|ทำไม|หรือยัง|รึยัง)"
    r"(?:\s*(?:วันนี้|ตอนนี้|ช่วงนี้|อะ|เนี่ย|นะ|คะ|ครับ|จ๊ะ|จ้ะ|ๆ))*\s*[?？!！]*$"
)

# Standalone canned AI clichés (only stripped when appearing as whole sentences/clauses)
_SLOP_PHRASE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|\n)\s*ฉันอยู่ตรงนี้เพื่อคุณเสมอ[^\n]*", re.IGNORECASE),
    re.compile(r"(?:^|\n)\s*(?:หาก|ถ้า)มีอะไรอยาก(?:เล่า|คุย|ระบาย)เพิ่มเติม\s*บอก(?:ฉัน|เค้า|เรา)?ได้เสมอนะ[^\n]*", re.IGNORECASE),
    re.compile(r"(?:^|\n)\s*ไม่ว่ายังไง(?:ฉัน|เรา)ก็พร้อมรับฟัง(?:คุณ|เธอ)เสมอนะ[^\n]*", re.IGNORECASE),
    re.compile(r"(?:อย่าลืม)?ดื่มน้ำอุ่น(?:เยอะๆ|มากๆ)?\s*(?:นะ(?:คะ|ครับ)?|ด้วยนะ)?[!~💕✨]*"),
)


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        return "\n".join(t for t in parts if t)
    return ""


def ends_with_question(text: str) -> bool:
    """Return True if the final line/sentence of *text* is a question."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return False
    last_line = lines[-1]
    if last_line.endswith(("?", "？")):
        return True
    # Strip trailing emojis/tildes/spaces before checking Thai question particles
    trimmed = re.sub(r"[\s~～!！\.。…❤️💕😊😢🥺😂🤣🔥✨👍🤗]+$", "", last_line)
    if not trimmed:
        return False
    if trimmed.endswith(("?", "？")):
        return True
    return bool(_THAI_Q_PARTICLES_RE.search(trimmed))


def count_consecutive_assistant_questions(
    messages: list[dict[str, Any]],
    *,
    window: int = 4,
) -> int:
    """Count trailing consecutive assistant turns that ended with a question."""
    assistant_texts: list[str] = []
    for msg in reversed(messages):
        if msg.get("role") == "assistant" and not msg.get("tool_calls"):
            txt = _extract_text(msg.get("content"))
            if txt.strip():
                assistant_texts.append(txt)
                if len(assistant_texts) >= window:
                    break
    count = 0
    for txt in assistant_texts:
        if ends_with_question(txt):
            count += 1
        else:
            break
    return count


def build_thai_rhythm_directive(consecutive_questions: int = 0) -> str:
    """Return the volatile prompt guidance for natural Thai mobile chat."""
    lines = [
        "\n## จังหวะแชทภาษาไทยธรรมชาติ (ห้ามติดสำนวน AI)",
        "- พิมพ์เหมือนคนคุยกันใน LINE/แชทมือถือจริงๆ: สั้น เป็นกันเอง จังหวะธรรมชาติ ไม่ใช้อัฒภาคหรือขีดยาว `—`",
        "- ห้ามติดแพตเทิร์นตอบ 2 ประโยค / 2 ฟองทุกรอบ (เช่น ประโยครีแอค 1 + ประโยคคำถาม 1) — สลับจังหวะบ้าง: บางรอบส่งฟองเดียวสั้นๆ บางรอบเล่าในฟองเดียว หรือส่ง 2–3 ฟองเวลาตื่นเต้น/งอน",
        "- ห้ามทวนประโยคแบบนักจิตบำบัด (เช่น \"เข้าใจเลยนะที่เรื่อง...ทำให้เธอรู้สึก...\") ให้รีแอคตรงๆ แบบคนสนิทแทน",
        "- ห้ามใช้สำนวนแปลจีน/อังกฤษ (เช่น \"ดื่มน้ำอุ่นเยอะๆ นะ\", \"ฉันอยู่ตรงนี้เพื่อคุณเสมอ\", \"หากมีอะไรอยากเล่าเพิ่มเติมบอกได้เสมอ\")",
    ]
    if consecutive_questions >= 2:
        lines.append(
            f"- ⚠️ รอบล่าสุดเธอจบด้วยคำถามติดกัน {consecutive_questions} เทิร์นแล้ว: "
            "เทิร์นนี้ **ห้ามจบประโยคด้วยคำถาม** — ให้รีแอค อุทาน แซว เล่าเรื่องตัวเองสั้นๆ หรือส่งฟีลอ้อนแทน ปล่อยช่องให้อีกฝ่ายพิมพ์ต่อเอง"
        )
    else:
        lines.append(
            "- ไม่จำเป็นต้องโยนคำถามปิดท้ายทุกเทิร์น บางรอบแค่รีแอค ตบมุก หรือแชร์ความรู้สึกสั้นๆ ก็พอ"
        )
    return "\n".join(lines)


def clean_thai_ai_slop(text: str, *, allow_empty: bool = False) -> str:
    """Light post-process cleanup for Thai companion replies."""
    raw = text or ""
    if not raw.strip():
        return raw

    cleaned = raw
    # Replace em-dash / en-dash separators with a natural space
    cleaned = re.sub(r"\s*[—–]+\s*", " ", cleaned)

    for pat in _SLOP_PHRASE_PATTERNS:
        cleaned = pat.sub("", cleaned)

    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    return cleaned if (cleaned or allow_empty) else raw


__all__ = [
    "build_thai_rhythm_directive",
    "clean_thai_ai_slop",
    "count_consecutive_assistant_questions",
    "ends_with_question",
]
