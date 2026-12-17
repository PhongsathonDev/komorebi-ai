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
from pathlib import Path
from typing import Any

_THAI_CHAR_RE = re.compile(r"[\u0e00-\u0e7f]")
_CJK_IDEOGRAPH_RE = re.compile(r"[\u4e00-\u9fff]")
_USER_CJK_OR_KANA_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff]")
_USER_TRANSLATE_OR_CJK_INTENT_RE = re.compile(
    r"(?:แปล(?:เป็น|ว่า|ให้)?|คำแปล|ภาษา(?:ญี่ปุ่น|จีน)|คันจิ|ฮิรางานะ|คาตาคานะ|พินอิน|"
    r"ชื่อ(?:จริง|ภาษา)?(?:ญี่ปุ่น|จีน)|เขียนเป็น(?:ญี่ปุ่น|จีน)|"
    r"translate|japanese|chinese|kanji|hanzi|hiragana|katakana|pinyin)",
    re.IGNORECASE,
)

# Leaked LLM markup / tool-call / reasoning wrappers
_LEAKED_TOOL_MARKUP_RE = re.compile(
    r"<\s*\|?\s*(?:DSML|antml)\s*\|\s*function_calls[^>]*>[\s\S]*?"
    r"<\s*/\s*\|?\s*(?:DSML|antml)\s*\|\s*function_calls\s*>"
    r"|<tool_call\b[^>]*>[\s\S]*?</tool_call\s*>"
    r"|<function_call\b[^>]*>[\s\S]*?</function_call\s*>",
    re.IGNORECASE,
)
_LEAKED_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning|scratchpad|reflection|internal)\b[^>]*>"
    r"[\s\S]*?"
    r"</(?:think|thinking|thought|reasoning|scratchpad|reflection|internal)\s*>",
    re.IGNORECASE,
)
_LEAKED_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|<>\n]{1,40}\|>|<｜[^｜<>\n]{1,40}｜>")
_BLOCK_HTML_TAG_RE = re.compile(
    r"<br\s*/?>|</?(?:div|p|section|article|header|footer|aside|li|ul|ol|blockquote|h[1-6])(?:\s+[^<>]*?)?>",
    re.IGNORECASE,
)
_GENERIC_XML_HTML_TAG_RE = re.compile(
    r"</?[A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z][A-Za-z0-9_-]*)?(?:\s+[^<>]*?)?\s*/?>",
)

# Mask URLs and inline code spans before CJK/English word leakage cleanup
_MASK_SPAN_RE = re.compile(r"https?://[^\s<>]+|`[^`\n]+`")

_CJK_PAREN_RE = re.compile(r"[（(]\s*[\u4e00-\u9fff][\u4e00-\u9fff\s，。、；：！？]*[）)]")
_CJK_RUN_RE = re.compile(r"[，。、；：！？]*[\u4e00-\u9fff]+(?:[\s，。、；：！？]*[\u4e00-\u9fff]+)*[，。、；：！？]*")

_LEAKED_EN_TO_TH: dict[str, str] = {
    "room": "ห้อง",
    "bedroom": "ห้องนอน",
    "bathroom": "ห้องน้ำ",
    "kitchen": "ครัว",
    "home": "บ้าน",
    "house": "บ้าน",
    "school": "โรงเรียน",
    "hospital": "โรงพยาบาล",
    "bed": "เตียง",
    "food": "อาหาร",
    "water": "น้ำ",
    "rain": "ฝน",
    "weather": "อากาศ",
    "movie": "หนัง",
    "book": "หนังสือ",
    "song": "เพลง",
    "music": "เพลง",
    "friend": "เพื่อน",
    "friends": "เพื่อนๆ",
    "cat": "แมว",
    "dog": "หมา",
    "today": "วันนี้",
    "tomorrow": "พรุ่งนี้",
    "yesterday": "เมื่อวาน",
    "desk": "โต๊ะ",
    "chair": "เก้าอี้",
    "window": "หน้าต่าง",
    "door": "ประตู",
    "bag": "กระเป๋า",
    "clothes": "เสื้อผ้า",
    "shoes": "รองเท้า",
}
_LEAKED_EN_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])("
    + "|".join(sorted(_LEAKED_EN_TO_TH.keys(), key=len, reverse=True))
    + r")(?![A-Za-z0-9_./-])",
    re.IGNORECASE,
)

_LEGACY_CN_SOUL_MARKERS: tuple[str, ...] = (
    "你是 HerAndHim",
    "核心性格",
    "交流风格",
    "情感与脾气",
    "底线原则",
    "本 Soul 文件在启动时加载",
    "虚拟女友",
    "虚拟男友",
)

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


def strip_leaked_markup(text: str) -> str:
    """Remove leaked LLM reasoning/tool/wrapper XML & HTML tags cleanly."""
    if not text:
        return ""
    cleaned = _LEAKED_TOOL_MARKUP_RE.sub("", text)
    cleaned = _LEAKED_THINK_BLOCK_RE.sub("", cleaned)
    cleaned = _LEAKED_SPECIAL_TOKEN_RE.sub("", cleaned)
    cleaned = _BLOCK_HTML_TAG_RE.sub("\n", cleaned)
    cleaned = _GENERIC_XML_HTML_TAG_RE.sub("", cleaned)
    return cleaned


def should_preserve_cjk(user_text: str = "") -> bool:
    """Return True when the user's latest message warrants keeping CJK characters."""
    if not user_text:
        return False
    return bool(
        _USER_CJK_OR_KANA_RE.search(user_text)
        or _USER_TRANSLATE_OR_CJK_INTENT_RE.search(user_text)
    )


def _with_masked_spans(text: str, fn: Any) -> str:
    """Apply *fn* while protecting URLs and inline code spans."""
    placeholders: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(placeholders)
        placeholders.append(match.group(0))
        return f"\x00MASK{idx}\x00"

    masked = _MASK_SPAN_RE.sub(_stash, text)
    transformed = fn(masked)
    for idx, original in enumerate(placeholders):
        transformed = transformed.replace(f"\x00MASK{idx}\x00", original)
    return transformed


def _strip_leaked_cjk(text: str) -> str:
    """Strip stray CJK ideographs (e.g. accidental Chinese leaks in Thai chat)."""
    if not _CJK_IDEOGRAPH_RE.search(text):
        return text

    def _apply(s: str) -> str:
        s = _CJK_PAREN_RE.sub("", s)
        s = _CJK_RUN_RE.sub("", s)
        # Remove empty CJK/ASCII brackets left immediately after stripping
        s = re.sub(r"（\s*）|\(\s*\)|「\s*」|『\s*』|【\s*】", "", s)
        return s

    return _with_masked_spans(text, _apply)


def _is_thai_char(ch: str) -> bool:
    return bool(ch) and ("\u0e00" <= ch <= "\u0e7f")


def _is_ascii_alnum(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _last_nonspace_on_line(s: str, pos: int) -> str:
    i = pos - 1
    while i >= 0 and s[i] in (" ", "\t"):
        i -= 1
    if i < 0 or s[i] == "\n":
        return ""
    return s[i]


def _first_nonspace_on_line(s: str, pos: int) -> str:
    i = pos
    n = len(s)
    while i < n and s[i] in (" ", "\t"):
        i += 1
    if i >= n or s[i] == "\n":
        return ""
    return s[i]


def _replace_leaked_english_words(text: str) -> str:
    """Replace isolated leaked English nouns in Thai context (e.g. อยู่Roomบ้าง -> อยู่ห้องบ้าง)."""
    if not _THAI_CHAR_RE.search(text):
        return text

    def _apply(s: str) -> str:
        out: list[str] = []
        cursor = 0
        for m in _LEAKED_EN_WORD_RE.finditer(s):
            start, end = m.span()
            word_lower = m.group(1).lower()
            replacement = _LEAKED_EN_TO_TH.get(word_lower)
            if not replacement:
                continue

            left_ns = _last_nonspace_on_line(s, start)
            right_ns = _first_nonspace_on_line(s, end)

            # Skip English phrases / alphanumeric identifiers (e.g. "living room", "Room 101")
            if _is_ascii_alnum(left_ns) or _is_ascii_alnum(right_ns):
                continue

            # Only replace when surrounded/anchored by Thai characters
            if not (_is_thai_char(left_ns) or _is_thai_char(right_ns)):
                continue

            # Avoid duplicating if the exact Thai word already sits right before it
            recent_left = s[max(0, start - len(replacement) - 2):start].rstrip(" \t")
            if recent_left.endswith(replacement):
                continue

            # Trim horizontal spaces directly between Thai characters and the replaced word
            emit_start = start
            if _is_thai_char(left_ns):
                while emit_start > cursor and s[emit_start - 1] in (" ", "\t"):
                    emit_start -= 1

            out.append(s[cursor:emit_start])
            out.append(replacement)

            next_cursor = end
            if _is_thai_char(right_ns):
                while next_cursor < len(s) and s[next_cursor] in (" ", "\t"):
                    next_cursor += 1
            cursor = next_cursor

        if cursor == 0:
            return s
        out.append(s[cursor:])
        return "".join(out)

    return _with_masked_spans(text, _apply)


def _normalize_thai_spacing(text: str) -> str:
    """Smooth out spaces and blank lines after tag/CJK/English leak removal."""
    cleaned = re.sub(r"[ \t]{2,}", " ", text)
    cleaned = re.sub(r"[ \t]+([\u0e31\u0e34-\u0e3a\u0e47-\u0e4e])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n[ \t]+", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def load_thai_soul_template() -> str:
    """Load the native 100% Thai Soul template from ``templates/soul/SOUL.th.md``."""
    tmpl_path = Path(__file__).resolve().parent.parent / "templates" / "soul" / "SOUL.th.md"
    try:
        return tmpl_path.read_text(encoding="utf-8")
    except OSError:
        return ""


def is_legacy_chinese_soul(text: str) -> bool:
    """Return True when *text* looks like the legacy Chinese SOUL.md template."""
    if not text or not text.strip():
        return False
    if any(marker in text for marker in _LEGACY_CN_SOUL_MARKERS):
        return True
    cjk_count = len(_CJK_IDEOGRAPH_RE.findall(text))
    if cjk_count == 0:
        return False
    thai_count = len(_THAI_CHAR_RE.findall(text))
    if cjk_count >= 60:
        return True
    return cjk_count >= 15 and cjk_count > thai_count * 0.2


def clean_thai_ai_slop(
    text: str,
    *,
    allow_empty: bool = False,
    user_text: str = "",
    preserve_cjk: bool | None = None,
) -> str:
    """Post-process cleanup for Thai companion replies.

    Strips leaked XML/HTML/reasoning tags, robotic em-dashes, canned AI slop
    clichés, stray CJK ideographs (unless *user_text* uses/requests CJK), and
    isolated leaked English nouns inside Thai sentences.
    """
    raw = text or ""
    if not raw.strip():
        return raw

    cleaned = strip_leaked_markup(raw)
    non_markup = _normalize_thai_spacing(cleaned)
    if not non_markup:
        return ""

    # Replace em-dash / en-dash separators with a natural space
    cleaned = re.sub(r"\s*[—–]+\s*", " ", cleaned)

    for pat in _SLOP_PHRASE_PATTERNS:
        cleaned = pat.sub("", cleaned)

    keep_cjk = should_preserve_cjk(user_text) if preserve_cjk is None else bool(preserve_cjk)
    if not keep_cjk:
        cleaned = _strip_leaked_cjk(cleaned)

    cleaned = _replace_leaked_english_words(cleaned)
    cleaned = _normalize_thai_spacing(cleaned)

    return cleaned if (cleaned or allow_empty) else non_markup


__all__ = [
    "build_thai_rhythm_directive",
    "clean_thai_ai_slop",
    "count_consecutive_assistant_questions",
    "ends_with_question",
    "is_legacy_chinese_soul",
    "load_thai_soul_template",
    "should_preserve_cjk",
    "strip_leaked_markup",
]
