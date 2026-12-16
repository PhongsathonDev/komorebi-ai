"""
Humanize — the shared "texts like a real person" toolkit.

Every delivery-side behaviour that makes the companion feel human lives here,
channel-agnostic, so the Telegram bot and the proactive scheduler share ONE
implementation:

  - reply_delay()   — a length-scaled, jittered pause before sending (slower
                      during her local sleep hours), so replies aren't instant.
  - split_burst()   — split a reply into 1–3 message bubbles on blank lines,
                      the way a real texter fires consecutive messages.
  - send_burst()    — deliver the bubbles with typing actions + human gaps.
  - pick_reaction() / maybe_react()
                    — a selective emoji reaction on the user's message (photo
                      ❤️, laughter 🤣, wins 🎉…), fired BEFORE the reply, like
                      a human seeing the message first. Selective by design:
                      reacting to everything reads as a bot.
  - humanize_gap()  — "about 3 hours" phrasing for absence awareness.
  - open_thread()   — the most emotionally-significant recent event with its
                      actual content, for specific follow-ups.

These once lived in one delivery path while another kept an older, flatter
version. Keeping them here is what stops that drift from coming back: a
realism fix landed once shows up everywhere she speaks.
"""

from __future__ import annotations

import asyncio
import logging
import random

logger = logging.getLogger(__name__)


# ── Reply pacing ──────────────────────────────────────────────────────────


def reply_delay(
    text: str,
    *,
    pace_multiplier: float = 1.0,
    availability: str = "free",
) -> float:
    """A short, human-feeling pause before sending — scales with length +
    jitter, physiological pace_multiplier, availability state, and sleep hours,
    hard-capped so live chat never feels hung."""
    n = len(text or "")
    mult = max(0.6, min(2.0, float(pace_multiplier or 1.0)))
    base = (0.7 + min(n, 360) * 0.011) * mult  # ~0.7s + up to ~4s before mult
    delay = base * random.uniform(0.6, 1.5)
    avail = (availability or "free").strip().lower()
    if avail in ("busy", "commuting"):
        delay += random.uniform(1.5, 3.0)
    elif avail == "sleeping":
        delay += random.uniform(2.5, 4.5)
    elif avail == "light_busy":
        delay += random.uniform(0.4, 1.2)
    try:
        from . import timectx
        if 1 <= timectx.now_in_bot_tz().hour < 7:
            delay += random.uniform(2.0, 5.0)  # groggy / slow at her night
    except Exception:
        pass
    return min(delay, 11.0)


# ── Multi-message bursts ──────────────────────────────────────────────────


def split_burst(text: str, max_parts: int = 3) -> list[str]:
    """Split a reply into 1–3 message bubbles on blank lines, like a real
    texter firing off consecutive messages.

    The persona prompt already asks her to write in short paragraphs
    separated by blank lines — those ARE the natural bubble boundaries.
    Merges down to ``max_parts`` by joining the shortest neighbours, so we
    never chop mid-thought. Single-paragraph replies pass through as one
    message. Each part respects Telegram's 4096-char limit.
    """
    text = (text or "").strip()
    if not text:
        return []
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    if len(paras) <= 1:
        return [text[:4096]]
    while len(paras) > max_parts:
        i = min(range(len(paras) - 1),
                key=lambda j: len(paras[j]) + len(paras[j + 1]))
        paras[i:i + 2] = [paras[i] + "\n\n" + paras[i + 1]]
    return [p[:4096] for p in paras]


async def send_burst(bot, chat_id, text: str, *, pace_multiplier: float = 1.0) -> bool:
    """Send a reply as 1–3 consecutive bubbles with human typing gaps.

    Between bubbles: a typing action + a short pause scaled to the length of
    the UPCOMING bubble (you type before you send), so the rhythm reads like
    a person, not a queue flush. Returns True if at least one bubble sent.
    """
    parts = split_burst(text)
    mult = max(0.6, min(2.0, float(pace_multiplier or 1.0)))
    sent = False
    for i, part in enumerate(parts):
        if i > 0:
            try:
                await bot.send_chat_action(chat_id=chat_id, action="typing")
            except Exception:
                pass
            gap = (0.8 + min(len(part), 200) * 0.012) * mult * random.uniform(0.6, 1.4)
            await asyncio.sleep(min(gap, 4.5))
        try:
            await bot.send_message(chat_id=chat_id, text=part)
            sent = True
        except Exception as exc:
            logger.warning("[humanize] burst send failed (part %d/%d): %s",
                           i + 1, len(parts), exc)
            break
    return sent


# ── Emoji reactions ───────────────────────────────────────────────────────

# Telegram only allows a fixed emoji set for reactions; these are all legal.
_REACT_PHOTO = ["❤️", "😍", "🥰", "🔥"]
_REACT_FUNNY = ["🤣", "😁"]
_REACT_SAD   = ["😢", "🤗"]
_REACT_LOVE  = ["😘", "❤️"]
_REACT_WIN   = ["🎉", "🏆", "👏"]


def pick_reaction(has_image: bool, text: str) -> str | None:
    """A human reacts to SOME messages — a photo almost always, a big feeling
    sometimes, ordinary logistics never. Returns an emoji or None."""
    t = (text or "").lower()
    if has_image and random.random() < 0.85:
        return random.choice(_REACT_PHOTO)
    if any(k in t for k in ("哈哈", "笑死", "😂", "🤣", "lmao", "lol", "haha",
                          "555", "ฮ่า", "ขำ", "ตลก", "ก๊าก")):
        return random.choice(_REACT_FUNNY) if random.random() < 0.5 else None
    if any(k in t for k in ("想你", "爱你", "miss you", "love you", "爱死",
                          "คิดถึง", "รักนะ", "รักเธอ", "รักพี่", "รักหนู", "จุ๊บ")):
        return random.choice(_REACT_LOVE) if random.random() < 0.6 else None
    if any(k in t for k in ("难过", "哭了", "累死", "崩溃", "😭", "sad", "awful", "terrible",
                          "เหนื่อย", "เศร้า", "ร้องไห้", "ไม่ไหว", "ท้อ", "เหงา", "แย่")):
        return random.choice(_REACT_SAD) if random.random() < 0.5 else None
    if any(k in t for k in ("通过了", "成功", "拿到", "offer", "升职", "过了", "passed", "got the job", "nailed",
                          "เย้", "ผ่านแล้ว", "ได้งาน", "สำเร็จ", "เก่งมาก", "สอบผ่าน")):
        return random.choice(_REACT_WIN) if random.random() < 0.7 else None
    return None


async def maybe_react(bot, chat_id, message_id, has_image: bool, text: str) -> None:
    """Best-effort emoji reaction on the user's message — the instant
    acknowledgment a real texter gives before typing a reply."""
    emoji = pick_reaction(has_image, text)
    if not emoji or message_id is None:
        return
    try:
        from telegram import ReactionTypeEmoji
        await bot.set_message_reaction(
            chat_id=chat_id, message_id=message_id,
            reaction=[ReactionTypeEmoji(emoji)],
        )
    except Exception as exc:
        logger.debug("[humanize] reaction skipped: %s", exc)


# ── Absence & follow-up awareness ─────────────────────────────────────────


def humanize_gap(mins: float) -> str:
    try:
        from . import lang as _lang
        is_th = _lang.is_thai()
    except Exception:
        is_th = False
    if mins < 60:
        return f"ประมาณ {int(mins)} นาที" if is_th else f"about {int(mins)} minutes"
    hrs = mins / 60.0
    if hrs < 24:
        n = int(round(hrs))
        return f"ประมาณ {n} ชั่วโมง" if is_th else f"about {n} hour{'s' if n != 1 else ''}"
    days = int(round(hrs / 24.0))
    return f"ประมาณ {days} วัน" if is_th else f"about {days} day{'s' if days != 1 else ''}"


def open_thread(agent) -> str:
    """The most emotionally-significant recent event (last 2 days) with its
    actual content — '{topic}: \"{summary}\"' — or '' if nothing qualifies.

    Prefers negative / high-intensity events (the ones a caring partner would
    circle back on) and skips filler topics.
    """
    try:
        events = agent.memory.emotional_graph.get_recent(days=2)
    except Exception:
        return ""
    cands = [
        e for e in events
        if (e.get("context_summary") or "").strip()
        and (e.get("topic") or "").lower() not in ("general", "greeting", "")
    ]
    if not cands:
        return ""

    def _score(e: dict) -> float:
        s = float(e.get("intensity", 0) or 0)
        if e.get("sentiment") == "negative":
            s += 0.5
        return s

    best = max(cands, key=_score)
    return f"{best.get('topic')}: \"{best.get('context_summary')}\""


def estimate_typing_seconds(text: str, *, pace_multiplier: float = 1.0) -> float:
    """Realistic typing duration (0.6-4.5s) scaled to upcoming bubble length & mood pace."""
    n = len((text or "").strip())
    mult = max(0.6, min(2.0, float(pace_multiplier or 1.0)))
    gap = (0.65 + min(n, 220) * 0.012) * mult * random.uniform(0.75, 1.25)
    return min(max(gap, 0.6), 4.5)


def line_loading_seconds(text_len: int) -> int:
    """Compute a valid LINE chat loading animation duration (multiple of 5 in [5, 60])."""
    n = max(0, int(text_len or 0))
    raw = 5 + min(n // 40, 5) * 5
    raw = max(5, min(60, raw))
    return ((raw + 4) // 5) * 5


def balance_line_bubbles(parts: list[str], max_bubbles: int = 3) -> list[str]:
    """Keep LINE bubbles balanced and within *max_bubbles* for economy Reply calls."""
    cleaned = [p.strip() for p in (parts or []) if p and p.strip()]
    if len(cleaned) <= 1:
        return cleaned
    while len(cleaned) > max(1, max_bubbles):
        i = min(
            range(len(cleaned) - 1),
            key=lambda j: len(cleaned[j]) + len(cleaned[j + 1]),
        )
        cleaned[i : i + 2] = [cleaned[i] + "\n\n" + cleaned[i + 1]]
    return cleaned


_TH_TYPO_SWAPS: list[tuple[str, str]] = [
    ("นะครับ", "นะคับบ"),
    ("นะคะ", "นะคัะ"),
    ("คิดถึง", "คิดถงึ"),
    ("กินข้าว", "กินขวา"),
    ("นอนหลับ", "นอนหัลบ"),
    ("เหนื่อย", "เหนื่อบ"),
    ("แป๊บนะ", "แป๊ปนะ"),
    ("กำลัง", "กำลงั"),
    ("วันนี้", "วนันี้"),
    ("ทำไม", "ทำมัย"),
]

_EN_TYPO_SWAPS: list[tuple[str, str]] = [
    ("going", "goign"),
    ("really", "relaly"),
    ("today", "toady"),
    ("coffee", "cofee"),
    ("sleepy", "slepey"),
    ("because", "becuase"),
    ("tonight", "tonihgt"),
    ("morning", "mornign"),
]


def maybe_add_typo_correction(
    bubbles: list[str],
    *,
    probability: float = 0.04,
    enabled: bool = True,
    is_thai: bool = False,
    rng: random.Random | None = None,
) -> list[str]:
    """Rarely introduce a realistic minor typo on the final bubble + a ``*word*`` fix."""
    if not enabled or not bubbles or probability <= 0:
        return list(bubbles or [])
    r = rng or random
    if r.random() >= probability:
        return list(bubbles)

    out = list(bubbles)
    last = out[-1]
    if not last or len(last) < 8 or "http" in last or "```" in last or "\n" in last:
        return out

    swaps = _TH_TYPO_SWAPS if is_thai else _EN_TYPO_SWAPS
    candidates = [(good, bad) for good, bad in swaps if good in last]
    if not candidates:
        return out
    good, bad = r.choice(candidates)
    out[-1] = last.replace(good, bad, 1)
    out.append(f"*{good}*")
    return out


# Standard LINE Messaging API free sticker presets grouped by mood/intent.
_LINE_STICKER_MAP: dict[str, list[tuple[str, str]]] = {
    "love": [("446", "1988"), ("446", "1990"), ("11537", "52002734")],
    "happy": [("446", "1989"), ("446", "1991"), ("11537", "52002735")],
    "laugh": [("446", "1992"), ("446", "1993"), ("11537", "52002738")],
    "shy": [("446", "1994"), ("11537", "52002739")],
    "sleepy": [("446", "2008"), ("446", "2009"), ("11537", "52002749")],
    "sad": [("446", "2003"), ("446", "2004"), ("11537", "52002744")],
    "cheer": [("446", "1995"), ("11537", "52002740")],
}


def pick_line_sticker(
    text: str,
    *,
    emotion: str = "",
    probability: float = 0.12,
    enabled: bool = True,
    rng: random.Random | None = None,
) -> dict[str, str] | None:
    """Occasionally pick an expressive LINE sticker matching the reply's mood."""
    if not enabled or probability <= 0:
        return None
    r = rng or random
    if r.random() >= probability:
        return None

    t = (text or "").lower()
    emo = (emotion or "").strip().lower()
    bucket = ""
    if emo in ("warmth", "love") or any(k in t for k in ("คิดถึง", "รัก", "กอด", "miss you", "love", "จุ๊บ")):
        bucket = "love"
    elif emo == "shy" or any(k in t for k in ("เขิน", "งื้อ", "blush")):
        bucket = "shy"
    elif emo == "playful" or any(k in t for k in ("555", "ฮ่า", "ขำ", "haha", "lol", "😂", "🤣")):
        bucket = "laugh"
    elif emo in ("sad", "hurt") or any(k in t for k in ("โอ๋", "กอดๆ", "เหนื่อย", "สู้ๆ", "ไม่เป็นไรนะ")):
        bucket = "sad"
    elif any(k in t for k in ("ฝันดี", "ง่วง", "นอน", "good night", "sleep")):
        bucket = "sleepy"
    elif emo == "happy" or any(k in t for k in ("เย้", "ยินดี", "เก่งมาก", "yay", "🎉")):
        bucket = "happy"
    else:
        bucket = "cheer"

    choices = _LINE_STICKER_MAP.get(bucket) or _LINE_STICKER_MAP["happy"]
    pkg_id, stk_id = r.choice(choices)
    return {"type": "sticker", "packageId": pkg_id, "stickerId": stk_id}


__all__ = ["reply_delay", "split_burst", "send_burst", "pick_reaction",
           "maybe_react", "humanize_gap", "open_thread",
           "estimate_typing_seconds", "line_loading_seconds", "balance_line_bubbles",
           "maybe_add_typo_correction", "pick_line_sticker"]
