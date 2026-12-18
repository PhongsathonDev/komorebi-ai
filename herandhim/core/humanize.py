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
import re
import threading
import time
from collections import deque
from typing import Any, Sequence

logger = logging.getLogger(__name__)


# ── Reply pacing ──────────────────────────────────────────────────────────

_COLD_PING_GAP_SECONDS = 900.0
_ACTIVE_RALLY_GAP_SECONDS = 180.0
_BUSY_AVAILABILITIES = frozenset({"light_busy", "busy", "commuting", "sleeping"})


def is_cold_or_busy_pacing(
    *,
    availability: str = "free",
    gap_seconds: float | None = None,
    skip_long_pause: bool = False,
) -> bool:
    """Return True when LINE pacing should use the slower pickup/busy cadence (12–22s)."""
    if skip_long_pause:
        return False
    avail = (availability or "free").strip().lower()
    if avail in _BUSY_AVAILABILITIES:
        return True
    if gap_seconds is not None and float(gap_seconds) > _COLD_PING_GAP_SECONDS:
        return True
    return False


def reply_delay(
    text: str,
    *,
    pace_multiplier: float = 1.0,
    availability: str = "free",
    gap_seconds: float | None = None,
    context_aware: bool = False,
    skip_long_pause: bool = False,
    rng: random.Random | None = None,
) -> float:
    """A human-feeling pause before sending.

    When ``context_aware=True`` (used by LINE), differentiates:
      - Crisis/High Distress (``skip_long_pause=True``): short responsive 1–4s
      - Cold Ping (>15m gap) or Busy/Commuting/Sleeping/Light Busy: 12–22s
      - Active Rally (<=3m gap and free) / fresh free chat: 2–7s
    """
    r = rng or random
    n = len(text or "")
    mult = max(0.6, min(2.0, float(pace_multiplier or 1.0)))
    avail = (availability or "free").strip().lower()

    if context_aware:
        length_factor = min(n, 240) / 240.0
        if skip_long_pause:
            delay = (1.5 + length_factor * 1.5) * r.uniform(0.8, 1.1)
            return max(1.0, min(delay, 4.0))
        if is_cold_or_busy_pacing(
            availability=avail,
            gap_seconds=gap_seconds,
            skip_long_pause=False,
        ):
            if avail == "sleeping":
                delay = 15.0 + length_factor * 4.0 + r.uniform(0.0, 3.0)
            elif avail in ("busy", "commuting"):
                delay = 13.5 + length_factor * 4.0 + r.uniform(0.0, 3.5)
            else:
                delay = 12.0 + length_factor * 4.5 + r.uniform(0.0, 4.5)
            return max(12.0, min(delay, 22.0))
        if gap_seconds is not None and float(gap_seconds) <= _ACTIVE_RALLY_GAP_SECONDS:
            delay = (2.0 + length_factor * 2.8) * mult * r.uniform(0.8, 1.15)
            return max(2.0, min(delay, 7.0))
        if gap_seconds is not None and float(gap_seconds) > _ACTIVE_RALLY_GAP_SECONDS:
            delay = (5.0 + length_factor * 3.0) * mult * r.uniform(0.85, 1.15)
            return max(4.5, min(delay, 10.5))
        delay = (2.5 + length_factor * 2.5) * mult * r.uniform(0.8, 1.15)
        return max(2.0, min(delay, 7.0))

    base = (0.7 + min(n, 360) * 0.011) * mult  # ~0.7s + up to ~4s before mult
    delay = base * r.uniform(0.6, 1.5)
    if avail in ("busy", "commuting"):
        delay += r.uniform(1.5, 3.0)
    elif avail == "sleeping":
        delay += r.uniform(2.5, 4.5)
    elif avail == "light_busy":
        delay += r.uniform(0.4, 1.2)
    try:
        from . import timectx
        if 1 <= timectx.now_in_bot_tz().hour < 7:
            delay += r.uniform(2.0, 5.0)  # groggy / slow at her night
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


# ── Delivery cadence: bubble rhythm, Thai trailing emoji, sticker cooldown ──

_EMOJI_UNIT = (
    r"(?:"
    r"[\U0001F1E0-\U0001FAFF]"
    r"[\U0001F3FB-\U0001F3FF\uFE0E\uFE0F]*"
    r"|"
    r"[\u2600-\u27BF]\uFE0F?"
    r")"
)
_TRAILING_EMOJI_RE = re.compile(
    rf"\s*(?:{_EMOJI_UNIT}(?:\u200D{_EMOJI_UNIT})*)+\s*$"
)
_STRONG_EMOJI_EMOTIONS = frozenset({"shy", "hurt", "annoyed"})
_STRONG_EMOJI_TEXT_RE = re.compile(
    r"(?:"
    r"เขิน|งื้อ|อ๊าย|หน้าแดง|ไม่เอาอะ|บ้าจริง|"
    r"งอน|ชิ[ๆ!]*|เชอะ|ไม่คุยด้วย|ใจร้าย|"
    r"5555+|ฮ่าๆ|ขำไม่ไหว|ขำหนัก|ก๊าก|ตลกมาก|"
    r"ฝันดี|ราตรีสวัสดิ์|good\s*night|goodnight|ไปนอน(?:ก่อน)?นะ|ง่วงไม่ไหว|"
    r"[🙈🤭😳🫣😤😒🙄😠💢😂🤣💤🌙]"
    r")",
    re.IGNORECASE,
)


def ends_with_emoji(text: str) -> bool:
    """Return True if *text* ends with a trailing emoji cluster."""
    s = (text or "").rstrip()
    if not s:
        return False
    return bool(_TRAILING_EMOJI_RE.search(s))


def strip_trailing_emoji(text: str) -> str:
    """Drop trailing emoji cluster(s) unless doing so would leave an empty string."""
    raw = (text or "").rstrip()
    if not raw:
        return ""
    stripped = _TRAILING_EMOJI_RE.sub("", raw).rstrip()
    return stripped if stripped else raw


def has_strong_emoji_emotion(text: str, *, emotion: str = "") -> bool:
    """Return True when the bubble/reply carries clear emotion (shy, sulk, big laugh, goodnight)."""
    emo = (emotion or "").strip().lower()
    if emo in _STRONG_EMOJI_EMOTIONS:
        return True
    return bool(_STRONG_EMOJI_TEXT_RE.search(text or ""))


def _join_bubbles_clean(bubbles: list[str], *, is_thai: bool = False) -> str:
    """Join multi-bubble text into one natural paragraph without duplicate trailing emojis."""
    if not bubbles:
        return ""
    if len(bubbles) == 1:
        return re.sub(r"[ \t]{2,}", " ", bubbles[0]).strip()
    adjusted = list(bubbles)
    if is_thai and ends_with_emoji(adjusted[-1]):
        for i in range(len(adjusted) - 1):
            if ends_with_emoji(adjusted[i]):
                adjusted[i] = strip_trailing_emoji(adjusted[i])
    joined = " ".join(p for p in adjusted if p)
    return re.sub(r"[ \t]{2,}", " ", joined).strip()


def sync_last_assistant_message(agent: Any, new_text: str) -> bool:
    """Sync the latest non-tool assistant message in ``agent.messages`` and persist if supported."""
    if agent is None or not new_text:
        return False
    msgs = getattr(agent, "messages", None)
    if not isinstance(msgs, list):
        return False
    for msg in reversed(msgs):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            break
        if role == "assistant" and not msg.get("tool_calls"):
            msg["content"] = new_text
            save_fn = getattr(agent, "_save", None)
            if callable(save_fn):
                try:
                    save_fn()
                except Exception:
                    pass
            return True
    return False


def vary_bubble_rhythm(
    parts: list[str],
    recent_bubble_counts: Sequence[int] | None,
    *,
    is_thai: bool = False,
    user_short_turn: bool = False,
    max_collapse_chars: int | None = None,
) -> list[str]:
    """Break 2-bubble monotony by collapsing multi-bubble replies to 1 bubble
    under short-user, after-multi, streak, or rolling-ratio guards."""
    cleaned = [p.strip() for p in (parts or []) if p and p.strip()]
    if len(cleaned) <= 1:
        return cleaned
    if any("```" in p for p in cleaned):
        return cleaned

    resolved_max_chars = (
        int(max_collapse_chars)
        if max_collapse_chars is not None
        else (140 if is_thai else 90)
    )
    joined = _join_bubbles_clean(cleaned, is_thai=is_thai)
    recent = list(recent_bubble_counts or [])

    if user_short_turn and len(joined) <= 110:
        return [joined]
    if recent and recent[-1] >= 2 and len(joined) <= 85:
        return [joined]
    if len(recent) >= 2 and recent[-1] >= 2 and recent[-2] >= 2 and len(joined) <= resolved_max_chars:
        return [joined]
    last4 = recent[-4:]
    if sum(1 for c in last4 if c >= 2) >= 3 and len(joined) <= max(resolved_max_chars, 170):
        return [joined]
    return cleaned


def regulate_thai_trailing_emoji(
    parts: list[str],
    recent_emoji_endings: Sequence[bool] | None,
    *,
    emotion: str = "",
    is_thai: bool = True,
) -> list[str]:
    """Drop casual trailing emojis after 2 consecutive emoji-ending turns, preserving
    clear emotional moments (shy, sulking, laughing hard, goodnight)."""
    cleaned = [p.strip() for p in (parts or []) if p and p.strip()]
    if not is_thai or not cleaned:
        return cleaned
    recent = list(recent_emoji_endings or [])
    if len(recent) < 2 or not (recent[-1] and recent[-2]):
        return cleaned

    emo = (emotion or "").strip().lower()
    out: list[str] = []
    for p in cleaned:
        if ends_with_emoji(p) and not has_strong_emoji_emotion(p, emotion=emo):
            out.append(strip_trailing_emoji(p))
        else:
            out.append(p)
    return out


class DeliveryCadenceTracker:
    """Thread-safe per-session tracker for bubble counts, emoji cadence, and sticker cooldown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _get_or_init_unlocked(self, session_id: str) -> dict[str, Any]:
        st = self._sessions.get(session_id)
        if st is None:
            st = {
                "bubble_counts": deque(maxlen=5),
                "emoji_endings": deque(maxlen=3),
                "turn_index": 0,
                "last_sticker_turn": None,
                "last_sticker_ts": None,
            }
            self._sessions[session_id] = st
        return st

    def begin_turn(self, session_id: str) -> int:
        with self._lock:
            st = self._get_or_init_unlocked(session_id)
            st["turn_index"] += 1
            return int(st["turn_index"])

    def recent_bubble_counts(self, session_id: str) -> list[int]:
        with self._lock:
            st = self._sessions.get(session_id)
            return list(st["bubble_counts"]) if st else []

    def recent_emoji_endings(self, session_id: str) -> list[bool]:
        with self._lock:
            st = self._sessions.get(session_id)
            return list(st["emoji_endings"]) if st else []

    def record_turn_delivery(
        self,
        session_id: str,
        *,
        bubble_count: int,
        ended_with_emoji: bool,
    ) -> None:
        with self._lock:
            st = self._get_or_init_unlocked(session_id)
            st["bubble_counts"].append(max(0, int(bubble_count)))
            st["emoji_endings"].append(bool(ended_with_emoji))

    def can_send_sticker(
        self,
        session_id: str,
        *,
        turn_index: int | None = None,
        now: float | None = None,
        user_sent_sticker: bool = False,
        cooldown_turns: int = 4,
        cooldown_seconds: float = 600.0,
    ) -> tuple[bool, int]:
        with self._lock:
            st = self._get_or_init_unlocked(session_id)
            if turn_index is None:
                st["turn_index"] += 1
                cur_turn = int(st["turn_index"])
            else:
                cur_turn = int(turn_index)
                if cur_turn > st["turn_index"]:
                    st["turn_index"] = cur_turn
            if user_sent_sticker:
                return True, cur_turn
            last_turn = st["last_sticker_turn"]
            last_ts = st["last_sticker_ts"]
            now_val = time.time() if now is None else float(now)
            if last_turn is not None and (cur_turn - last_turn) < cooldown_turns:
                return False, cur_turn
            if last_ts is not None and (now_val - last_ts) < cooldown_seconds:
                return False, cur_turn
            return True, cur_turn

    def record_sticker_sent(
        self,
        session_id: str,
        *,
        turn_index: int,
        now: float | None = None,
    ) -> None:
        with self._lock:
            st = self._get_or_init_unlocked(session_id)
            st["last_sticker_turn"] = int(turn_index)
            st["last_sticker_ts"] = time.time() if now is None else float(now)

    def reset(self, session_id: str | None = None) -> None:
        with self._lock:
            if session_id is None:
                self._sessions.clear()
            else:
                self._sessions.pop(session_id, None)


_DEFAULT_CADENCE_TRACKER = DeliveryCadenceTracker()


def reset_delivery_cadence(session_id: str | None = None) -> None:
    """Reset the shared delivery cadence tracker (for session resets or tests)."""
    _DEFAULT_CADENCE_TRACKER.reset(session_id)


def pick_line_sticker(
    text: str,
    *,
    emotion: str = "",
    probability: float = 0.12,
    enabled: bool = True,
    rng: random.Random | None = None,
    session_id: str = "",
    user_sent_sticker: bool = False,
    now: float | None = None,
    cooldown_turns: int = 4,
    cooldown_seconds: float = 600.0,
    turn_index: int | None = None,
    tracker: DeliveryCadenceTracker | None = None,
) -> dict[str, str] | None:
    """Occasionally pick an expressive LINE sticker matching the reply's mood,
    enforcing a per-session cooldown (default: >=4 turns and >=10 min, unless the user
    just sent a sticker)."""
    if not enabled or probability <= 0:
        return None
    active_tracker = tracker or _DEFAULT_CADENCE_TRACKER
    resolved_turn: int | None = turn_index
    if session_id:
        allowed, resolved_turn = active_tracker.can_send_sticker(
            session_id,
            turn_index=turn_index,
            now=now,
            user_sent_sticker=user_sent_sticker,
            cooldown_turns=cooldown_turns,
            cooldown_seconds=cooldown_seconds,
        )
        if not allowed:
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
    if session_id and resolved_turn is not None:
        active_tracker.record_sticker_sent(session_id, turn_index=resolved_turn, now=now)
    return {"type": "sticker", "packageId": pkg_id, "stickerId": stk_id}


__all__ = ["reply_delay", "is_cold_or_busy_pacing", "split_burst", "send_burst",
           "pick_reaction", "maybe_react", "humanize_gap", "open_thread",
           "estimate_typing_seconds", "line_loading_seconds", "balance_line_bubbles",
           "maybe_add_typo_correction", "pick_line_sticker",
           "ends_with_emoji", "strip_trailing_emoji", "has_strong_emoji_emotion",
           "vary_bubble_rhythm", "regulate_thai_trailing_emoji",
           "sync_last_assistant_message",
           "DeliveryCadenceTracker", "reset_delivery_cadence"]
