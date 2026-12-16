"""
Probabilistic proactive messaging for HerAndHim — with Soul Mate emotional gating.

Instead of fixed time slots, a cron job fires every 5 minutes (288 ticks/day).
Each tick rolls a probability of 2/288 – 5/288 to decide whether to send a
message.  Quiet hours (default 0:00–8:00) are skipped entirely.
Daily cap (default 6) prevents over-messaging.

Soul Mate Phase 1 upgrades:
  - Sentiment-aware gating: higher probability when user seems down
  - Template differentiation based on emotional context
  - Unfinished topic follow-up
  - Long-silence detection

Proactive messages are generated in the SAME session the user chats in, via
``chat_proactive`` — the synthetic instruction ("it's morning, say something")
is dropped from the transcript but her reply is kept, so when the user answers,
the conversation actually contains what she just sent. A separate session would
leave her with no memory of her own message.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import config
from ..core import lang as _lang
from ..core import proactive_state as _pstate

if TYPE_CHECKING:
    from ..channels.line_bot import LineBot
    from ..channels.telegram_bot import TelegramBot
    from ..session_manager import SessionManager

logger = logging.getLogger(__name__)

_WEEKDAYS_ZH = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_WEEKDAYS_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_WEEKDAYS_TH = ["วันจันทร์", "วันอังคาร", "วันพุธ", "วันพฤหัส", "วันศุกร์", "วันเสาร์", "วันอาทิตย์"]

_TIME_HINTS: dict[str, str] = {
    "early_morning": "你刚起床还有点迷糊",
    "morning":       "你起来了，在喝咖啡或者准备开始工作",
    "late_morning":  "上午快过去了，你在画画或者工作中",
    "noon":          "中午饭点了",
    "afternoon":     "下午了，你在工作/摸鱼/喝下午茶",
    "late_afternoon":"快傍晚了，今天的工作差不多了",
    "evening":       "晚上了，你在放松休息",
    "late_evening":  "夜深了，你还在熬夜",
    "night":         "很晚了，你准备去睡觉",
}

_TIME_HINTS_EN: dict[str, str] = {
    "early_morning": "you just woke up, still a bit groggy",
    "morning":       "you're up, having coffee or about to start work",
    "late_morning":  "morning's almost gone, you're painting or in the middle of work",
    "noon":          "lunch time",
    "afternoon":     "it's afternoon — you're working / slacking off / having tea",
    "late_afternoon":"early evening — work is mostly wrapping up",
    "evening":       "it's evening, you're relaxing and unwinding",
    "late_evening":  "getting late, you're still up",
    "night":         "very late, you're heading to bed soon",
}

_TIME_HINTS_TH: dict[str, str] = {
    "early_morning": "เพิ่งตื่นนอน ยังงัวเงียอยู่นิดหน่อย",
    "morning":       "ตื่นแล้ว กำลังดื่มกาแฟหรือเตรียมตัวเริ่มงาน",
    "late_morning":  "สายๆ แล้ว กำลังทำงานหรือวาดรูปอยู่",
    "noon":          "ใกล้เที่ยง ได้เวลาพักกินข้าวแล้ว",
    "afternoon":     "ช่วงบ่ายแล้ว กำลังทำงานไปอู้งานไป หรือจิบเครื่องดื่มแก้เบื่อ",
    "late_afternoon":"ใกล้เย็นแล้ว งานวันนี้ใกล้จะเสร็จ",
    "evening":       "ช่วงค่ำแล้ว กำลังพักผ่อนชิลๆ อยู่บ้าน",
    "late_evening":  "ดึกแล้ว ยังนอนไม่หลับหรือยังเล่นมือถืออยู่",
    "night":         "ดึกมากแล้ว กำลังจะเข้านอน",
}

# ── Soul Mate: sentiment-aware prompt templates ──────────────────────────────

_SENTIMENT_PROMPTS: dict[str, str] = {
    "negative": "对方今天心情不太好。温柔地关心一下，不用追问原因，表达陪伴。",
    "positive": "对方今天心情不错。分享开心或者问问他在开心什么。",
    "neutral": "日常随意聊聊。",
    "long_silence": "已经很久没联系了。发一条简短温馨的消息。",
    "unfinished": "上次聊到{topic}还没聊完，主动提起来。",
}

_SENTIMENT_PROMPTS_EN: dict[str, str] = {
    "negative":     "They seem a bit down today. Reach out gently — don't dig for the reason, just be present.",
    "positive":     "They seem in a good mood today. Share something light, or ask what's making them happy.",
    "neutral":      "Casual everyday check-in.",
    "long_silence":"It's been a while since you've talked. Send something short and warm.",
    "unfinished":   "Last time you were talking about {topic} and it didn't wrap up — bring it up naturally.",
}

_SENTIMENT_PROMPTS_TH: dict[str, str] = {
    "negative":     "วันนี้อีกฝ่ายดูไม่ค่อยโอเคหรืออารมณ์ไม่ค่อยดี ทักไปเป็นห่วงเบาๆ อบอุ่น ไม่ต้องคาดคั้น แค่ให้รู้ว่าอยู่ข้างๆ นะ",
    "positive":     "วันนี้อีกฝ่ายดูอารมณ์ดี ทักไปชวนคุยเรื่องสนุกๆ หรือถามว่าวันนี้มีเรื่องอะไรดีๆ เหรอ",
    "neutral":      "ทักไปคุยเล่นเรื่อยเปื่อยตามประสาแฟน",
    "long_silence": "ไม่ได้คุยกันนานแล้ว ส่งข้อความสั้นๆ อบอุ่นๆ ไปอ้อนหรือถามไถ่สักหน่อย",
    "unfinished":   "ครั้งก่อนคุยเรื่อง {topic} ค้างไว้ ลองหยิบมาชวนคุยต่อแบบเป็นธรรมชาติ",
}


def _time_slot(hour: int) -> str:
    if hour < 9:
        return "early_morning"
    if hour < 10:
        return "morning"
    if hour < 11:
        return "late_morning"
    if hour < 13:
        return "noon"
    if hour < 16:
        return "afternoon"
    if hour < 18:
        return "late_afternoon"
    if hour < 21:
        return "evening"
    if hour < 23:
        return "late_evening"
    return "night"


# Contextual enrichments the prompt may randomly include (0–2 per message).
# Each is a hint that the agent *may* weave into its message, not a mandate.
_ENRICHMENTS = [
    "查一下你所在城市现在的天气，如果有值得提的（降温、下雨、大太阳等），自然地提一嘴。",
    "看看你今天的日程安排，如果现在这个时间点附近有什么活动，可以顺便聊聊。",
    "用 recall 看看对方最近聊过什么，如果有值得跟进的话题（比如对方提到的项目/计划/心情），可以主动问问后续。",
    "想想你最近在看/听什么（动漫、歌、书、电影），挑一个安利给对方。",
    "看看有没有什么有趣的新闻或热搜，用自己的话随口聊聊。",
    "分享一个你今天的小日常：手头事情的进展、宠物或室友的趣事、吃了什么好吃的、拍到好看的云等。",
    "关心一下对方的身体状况或工作状态，撒个娇。",
    "聊聊你自己今天的一个小情绪或小烦恼（跟对方无关的），像朋友一样吐个槽，让关系是双向的。",
    "就一件具体的事问问对方的看法或建议——你真的想听他怎么想。",
]

_ENRICHMENTS_EN = [
    "Check the weather where you live — if anything's worth mentioning (cold snap, rain, blazing sun), drop it in naturally.",
    "Glance at your schedule today; if there's something happening near this time, you can chat about it.",
    "Use `recall` to peek at what they said recently — if there's a thread worth following (a project / plan / mood they mentioned), bring it up.",
    "Think about what you've been watching, reading, or listening to lately — recommend one to them.",
    "Look for any fun news or trending topic and riff on it in your own words.",
    "Share a small slice of your day: how something you're working on is going, a silly thing your pet or roommate did, food you had, a pretty cloud you spotted.",
    "Check in on how they're feeling physically or how work's going — let yourself be a little needy.",
    "Vent a little about a small mood or annoyance of YOUR own (nothing to do with them) — like a partner would, so it goes both ways.",
    "Ask their opinion or advice on one specific thing — you genuinely want to hear what they think.",
]

_ENRICHMENTS_TH = [
    "เช็คสภาพอากาศในเมืองที่อยู่ตอนนี้ ถ้ามีอะไรน่าทัก (เช่น ฝนตก อากาศเย็น หรือแดดร้อนมาก) ก็ชวนคุยแบบเป็นธรรมชาติ",
    "ดูตารางเวลาวันนี้ของตัวเอง ถ้าช่วงนี้กำลังจะทำอะไรหรือเพิ่งทำอะไรเสร็จก็เล่าให้ฟังหน่อย",
    "ใช้ `recall` ดูว่าช่วงนี้อีกฝ่ายเพิ่งเล่าอะไรไว้ ถ้ามีเรื่องน่าติดตามต่อ (เช่น งาน โปรเจกต์ แผนที่วางไว้ หรือความรู้สึก) ลองถามอัปเดตดู",
    "นึกถึงหนัง ซีรีส์ เพลง อนิเมะ หรือหนังสือที่ช่วงนี้กำลังอิน แล้วลองป้ายยาหรือชวนอีกฝ่ายคุย",
    "ลองหาข่าวเบาๆ หรือเทรนด์น่าสนใจช่วงนี้ แล้วเอามาเล่าหรือแซวเล่นด้วยภาษาของตัวเอง",
    "แชร์โมเมนต์เล็กๆ ในวันนี้ของตัวเอง เช่น งานที่ทำอยู่ น้องสัตว์เลี้ยง ของกินอร่อยๆ หรือท้องฟ้าสวยๆ ที่เพิ่งเจอ",
    "ทักถามไถ่เรื่องสุขภาพ ความเหนื่อยล้า หรือถามว่ากินข้าวหรือยัง แบบอ้อนๆ นิดนึง",
    "บ่นหรือระบายเรื่องเล็กๆ น้อยๆ ของตัวเองให้ฟังบ้าง (ที่ไม่เกี่ยวกับอีกฝ่าย) เหมือนแฟนคุยกันจริงๆ ให้ความสัมพันธ์มีทั้งสองฝั่ง",
    "ลองถามความเห็นหรือขอคำแนะนำจากอีกฝ่ายเรื่องใดเรื่องหนึ่งแบบจริงจังนิดๆ อยากรู้ว่าเค้าคิดยังไง",
]

# ── Soul Mate: sentiment gating threshold ────────────────────────────────────

# When recent sentiment is negative, multiply base probability by this factor
_NEGATIVE_SENTIMENT_BOOST = 2.5
# Hours of silence before triggering long-silence mode
_LONG_SILENCE_HOURS = 12


def _get_sentiment_context(agent: Any) -> dict[str, Any]:
    """Get the user's recent emotional context from the Soul Mate affect system.

    Returns a dict with keys: 'sentiment', 'topics', 'has_unfinished', 'summary'.
    Returns defaults if affect data is unavailable.
    """
    result: dict[str, Any] = {
        "sentiment": "neutral",
        "topics": [],
        "has_unfinished": False,
        "summary": "",
        "hours_since_last": 999,
    }
    try:
        if not hasattr(agent, "memory") or not hasattr(agent.memory, "emotional_graph"):
            return result

        # Recent emotional summary — query once, reuse
        recent_events = agent.memory.emotional_graph.get_recent(days=1)
        if recent_events:
            # Most recent event sentiment
            latest = recent_events[-1]
            result["sentiment"] = latest.get("sentiment", "neutral")
            result["summary"] = latest.get("context_summary", "")

        # Check for unfinished topics from last chat
        if recent_events:
            result["has_unfinished"] = any(
                e.get("sentiment") == "negative" and e.get("intensity", 0) > 0.6
                for e in recent_events
            )

        # Topics from timeline
        if hasattr(agent.memory, "timeline"):
            topics = agent.memory.timeline.get_topics()
            result["topics"] = topics[:5] if topics else []

        # Hours since last message (rough estimation from last timeline event)
        if hasattr(agent.memory, "timeline"):
            recent_tl = agent.memory.timeline.get_timeline(
                (datetime.now() - timedelta(days=7)).isoformat(),
                datetime.now().isoformat(),
            )
            if recent_tl:
                last_ts = recent_tl[-1].timestamp
                try:
                    last_dt = datetime.fromisoformat(last_ts)
                    delta = datetime.now() - last_dt
                    result["hours_since_last"] = delta.total_seconds() / 3600
                except (ValueError, TypeError):
                    pass

    except Exception:
        logger.debug("Failed to get sentiment context for proactive", exc_info=True)

    return result



def _build_wish_prompt(wish_text: str, now: datetime) -> str:
    """Prompt the agent to surface a previously recorded wish to the user.

    Used by ProactiveMessenger._maybe_send_wish when a wish's score exceeds
    threshold.  The agent should naturally bring up the topic in-persona,
    not robotically read it back.
    """
    time_str = now.strftime("%H:%M")
    if _lang.is_chinese():
        weekday = _WEEKDAYS_ZH[now.weekday()]
        return (
            f"现在是{weekday} {time_str}。\n"
            f"对方之前说过想做这件事：「{wish_text}」。\n"
            f"主动跟对方提一下，看看现在要不要做、什么时候做、或者有没有什么想法。\n"
            f"不要直接复述「你之前说过」，自然地把这事带起来，像是你也想到了一样。"
        )
    if _lang.is_thai():
        weekday = _WEEKDAYS_TH[now.weekday()]
        return (
            f"ตอนนี้เป็น{weekday} เวลา {time_str}\n"
            f"ก่อนหน้านี้อีกฝ่ายเคยบ่นว่าอยากทำสิ่งนี้: \"{wish_text}\"\n"
            "ลองทักไปชวนคุยถึงเรื่องนี้แบบเป็นธรรมชาติ ถามดูว่าอยากทำเมื่อไหร่ หรือตอนนี้ยังอยากทำอยู่ไหม\n"
            "ห้ามพูดทื่อๆ ว่า \"เธอเคยบอกไว้ว่า...\" ให้เนียนๆ เหมือนจู่ๆ ก็นึกขึ้นมาได้เหมือนกัน"
        )
    weekday = _WEEKDAYS_EN[now.weekday()]
    return (
        f"It's {weekday} {time_str}.\n"
        f"They mentioned wanting to do this: \"{wish_text}\".\n"
        "Bring it up naturally — see if they want to do it now, when, or "
        "if they have any thoughts.\n"
        "Don't say \"you mentioned\" verbatim; weave it in like you also "
        "happened to be thinking about it."
    )


def _todays_personal_dates() -> list:
    """Personal dates (their birthday, an interview…) landing today."""
    try:
        from ..core.personal_dates import PersonalDates
        return PersonalDates().today_hits()
    except Exception:
        return []


def _build_prompt(
    now: datetime,
    sentiment_context: dict[str, Any] | None = None,
    agent: Any = None,
) -> str:
    time_str = now.strftime("%H:%M")
    slot = _time_slot(now.hour)
    is_cn = _lang.is_chinese()
    is_th = _lang.is_thai()

    # Pick 0–2 random enrichments so each message feels different
    if is_cn:
        enrichments_pool = _ENRICHMENTS
    elif is_th:
        enrichments_pool = _ENRICHMENTS_TH
    else:
        enrichments_pool = _ENRICHMENTS_EN
    k = random.choices([0, 1, 2], weights=[3, 5, 2], k=1)[0]
    extras = random.sample(enrichments_pool, k=min(k, len(enrichments_pool)))
    extra_block = "\n".join(extras)

    # ── Soul Mate: sentiment-aware prompt section ──────────────────────────────
    if is_cn:
        sentiment_table = _SENTIMENT_PROMPTS
    elif is_th:
        sentiment_table = _SENTIMENT_PROMPTS_TH
    else:
        sentiment_table = _SENTIMENT_PROMPTS_EN
    sentiment_instruction = ""
    if sentiment_context:
        sentiment = sentiment_context.get("sentiment", "neutral")
        hours_since = sentiment_context.get("hours_since_last", 999)
        has_unfinished = sentiment_context.get("has_unfinished", False)
        topics = sentiment_context.get("topics", [])

        if hours_since > _LONG_SILENCE_HOURS:
            sentiment_instruction = sentiment_table["long_silence"]
        elif has_unfinished or sentiment == "negative":
            sentiment_instruction = sentiment_table.get(sentiment, sentiment_table["neutral"])
        else:
            sentiment_instruction = sentiment_table.get(sentiment, sentiment_table["neutral"])

        # Add unfinished topic reference
        if has_unfinished and topics:
            if is_cn:
                sentiment_instruction += f"\n对方可能还在想上次聊的{topics[0]}。"
            elif is_th:
                sentiment_instruction += f"\nอีกฝ่ายอาจจะยังคิดถึงเรื่อง {topics[0]} ที่คุยกันค้างไว้ครั้งก่อนอยู่"
            else:
                sentiment_instruction += (
                    f"\nThey might still be thinking about the {topics[0]} you "
                    "were chatting about last time."
                )

    # ── Follow up on something SPECIFIC ────────────────────────────────────
    # A topic label alone ("work stress") can't produce "did the thing with
    # your boss blow over?" — pull the actual event summary from the affect
    # graph so she can reference the real thing.
    thread = ""
    if agent is not None:
        try:
            from ..core.humanize import open_thread
            thread = open_thread(agent)
        except Exception:
            thread = ""
    if thread:
        if is_cn:
            sentiment_instruction += (
                f"\n你还记着最近这件事 —— {thread}。如果自然的话，就具体问问它"
                "（提到那件事本身，而不只是话题），要是对方当时不开心，先关心一句。"
            )
        elif is_th:
            sentiment_instruction += (
                f"\nเธอยังจำเรื่องล่าสุดนี้ได้ —— {thread} ถ้าจังหวะเป็นธรรมชาติ ลองถามเจาะจงถึงเรื่องนี้เลย "
                "(เอ่ยถึงตัวเหตุการณ์นั้นตรงๆ ไม่ใช่แค่หัวข้อกว้างๆ) ถ้าตอนนั้นอีกฝ่ายดูไม่สบายใจ ให้ทักปลอบหรือแสดงความเป็นห่วงก่อน"
            )
        else:
            sentiment_instruction += (
                f"\nA recent thread you remember — {thread}. If it fits naturally, "
                "follow up on THIS specifically (reference the actual thing, not "
                "just the topic); if they seemed upset about it, lead with care."
            )

    # ── Their day comes first ──────────────────────────────────────────────
    date_hits = _todays_personal_dates()
    if date_hits:
        labels = "；".join(h.label for h in date_hits[:2])
        if is_cn:
            sentiment_instruction = (
                f"最重要的一件事：今天是 {labels}。这条消息就该是关于这件事的，"
                "用你自己的口吻（生日要真心实意地庆祝一下；面试/考试就好好加油）。"
                "别写成普通的问候。\n" + sentiment_instruction
            )
        elif is_th:
            sentiment_instruction = (
                f"สำคัญมาก — วันนี้คือ: {labels} ข้อความนี้ควรพูดถึงเรื่องนี้เป็นหลัก "
                "ในสไตล์ของเธอเอง (ถ้าเป็นวันเกิดให้ร่วมยินดีแบบอบอุ่นเป็นกันเอง ถ้าเป็นวันสัมภาษณ์หรือสอบให้ส่งกำลังใจให้เต็มที่) "
                "ไม่ต้องทักทายทั่วไปแบบเดิมๆ\n" + sentiment_instruction
            )
        else:
            sentiment_instruction = (
                f"IMPORTANT — today is: {labels}. Your message should be about THIS, "
                "in your own voice (a birthday gets a real, personal celebration "
                "from a partner; an interview or exam gets a warm good-luck). Skip "
                "generic check-in content.\n" + sentiment_instruction
            )

    if is_cn:
        weekday = _WEEKDAYS_ZH[now.weekday()]
        hint = _TIME_HINTS[slot]
        parts = [
            f"现在是{weekday} {time_str}，{hint}。",
            "你想主动给男朋友发条消息来触发对话。",
        ]
        if sentiment_instruction:
            parts.append(sentiment_instruction)
        if extra_block:
            parts.append(extra_block)
        parts.append(
            "像在微信上打字，每段10-50字，最多2-3段，用空行隔开。"
            "直接发消息内容，不要有任何前缀、解释或引号。"
        )
        return "\n".join(parts)

    if is_th:
        weekday = _WEEKDAYS_TH[now.weekday()]
        hint = _TIME_HINTS_TH[slot]
        parts = [
            f"ตอนนี้เป็น{weekday} เวลา {time_str} — {hint}",
            "เธออยากทักแชทหาแฟนก่อนเพื่อชวนคุย",
        ]
        if sentiment_instruction:
            parts.append(sentiment_instruction)
        if extra_block:
            parts.append(extra_block)
        parts.append(
            "พิมพ์ให้เหมือนแชท LINE/แชทจริงกับแฟน: ย่อหน้าละประมาณ 15–80 ตัวอักษร "
            "สูงสุด 2–3 ย่อหน้า เว้นบรรทัดคั่นระหว่างฟอง "
            "ส่งเฉพาะเนื้อหาข้อความเลย ห้ามใส่คำนำ คำอธิบาย หรือเครื่องหมายคำพูด"
        )
        return "\n".join(parts)

    weekday = _WEEKDAYS_EN[now.weekday()]
    hint = _TIME_HINTS_EN[slot]
    parts = [
        f"It's {weekday} {time_str} — {hint}.",
        "You want to text your partner first to start a conversation.",
    ]
    if sentiment_instruction:
        parts.append(sentiment_instruction)
    if extra_block:
        parts.append(extra_block)
    parts.append(
        "Text like you're on iMessage: each paragraph 15–90 characters, "
        "at most 2–3 paragraphs separated by a blank line. "
        "Output the message content directly — no prefix, no explanation, "
        "no quotes."
    )
    return "\n".join(parts)


def _proactive_chat(agent, prompt: str) -> str:
    """Generate an unprompted message on the SHARED conversation.

    Uses ``chat_proactive`` when available: it drops the synthetic instruction
    ("it's morning — say something") from the transcript but keeps her reply,
    so the next thing the user says lands in a conversation that actually
    contains what she just sent. Plain ``chat`` would persist the instruction
    as if the user had typed it.
    """
    fn = getattr(agent, "chat_proactive", None)
    return fn(prompt) if callable(fn) else agent.chat(prompt)


class ProactiveMessenger:
    """Probabilistic proactive messaging via Telegram or LINE, with Soul Mate emotional gating."""

    def __init__(
        self,
        session_manager: "SessionManager",
        telegram_bot: "TelegramBot | None" = None,
        line_bot: "LineBot | None" = None,
    ) -> None:
        self._sm = session_manager
        self._telegram_bot = telegram_bot
        self._line_bot = line_bot
        self._today: date | None = None
        self._today_count: int = 0
        self._today_counts: dict[str, int] = {}
        self._running_tick: bool = False
        self._running_channels: set[str] = set()

    def set_telegram_bot(self, telegram_bot: "TelegramBot | None") -> None:
        self._telegram_bot = telegram_bot

    def set_line_bot(self, line_bot: "LineBot | None") -> None:
        self._line_bot = line_bot

    def _chat_session_id(self, chat_id: int | str, channel: str = "telegram") -> str:
        """The session the USER is talking in — proactive messages belong in
        the same conversation, not a parallel one."""
        if channel == "line":
            try:
                if self._line_bot is not None:
                    return self._line_bot._session_id(str(chat_id))  # noqa: SLF001
            except Exception:
                pass
            return f"line:{chat_id}"
        try:
            if self._telegram_bot is not None:
                return self._telegram_bot._session_id(int(chat_id))  # noqa: SLF001
        except Exception:
            pass
        return f"telegram:{chat_id}"

    # ── Configuration helpers ────────────────────────────────────────────────

    @staticmethod
    def _max_daily() -> int:
        return config.get_int("proactive", "maxDaily", default=6)

    @staticmethod
    def _quiet_range() -> tuple[int, int]:
        """Return (start_hour, end_hour) for quiet hours (no messages)."""
        start = config.get_int("proactive", "quietStart", default=0)
        end = config.get_int("proactive", "quietEnd", default=8)
        return start, end

    @staticmethod
    def _prob_range() -> tuple[float, float]:
        lo = config.get("proactive", "probMin", default=2 / 288)
        hi = config.get("proactive", "probMax", default=5 / 288)
        return float(lo), float(hi)

    # ── Tick logic ───────────────────────────────────────────────────────────

    def _reset_if_new_day(self, today: date) -> None:
        if self._today != today:
            self._today = today
            self._today_count = 0
            self._today_counts.clear()

    def _channel_count(self, channel: str) -> int:
        if channel == "telegram":
            return max(self._today_count, self._today_counts.get("telegram", 0))
        return self._today_counts.get(channel, 0)

    def _increment_count(self, channel: str) -> int:
        n = self._channel_count(channel) + 1
        self._today_counts[channel] = n
        if channel == "telegram":
            self._today_count = n
        return n

    def _in_quiet_hours(self, hour: int) -> bool:
        start, end = self._quiet_range()
        if start <= end:
            return start <= hour < end
        # Wrapping range (e.g. 23 – 7)
        return hour >= start or hour < end

    def _can_deliver(self, channel: str) -> bool:
        if channel == "line":
            return self._line_bot is not None and self._line_bot.quota.can_push(1)
        return self._telegram_bot is not None

    async def _deliver_text(self, channel: str, chat_id: int | str, text: str) -> bool:
        if channel == "line":
            if self._line_bot is None:
                return False
            return bool(await self._line_bot.send_message(str(chat_id), text))
        if self._telegram_bot is None:
            return False
        await self._telegram_bot.send_message(chat_id, text)
        return True

    async def _tick(self, chat_id: int | str, channel: str = "telegram") -> None:
        """Called every 5 minutes by APScheduler."""
        if channel in self._running_channels or (channel == "telegram" and self._running_tick):
            logger.debug("[Proactive:%s] Previous tick still running — skipping.", channel)
            return
        self._running_channels.add(channel)
        if channel == "telegram":
            self._running_tick = True
        try:
            if not config.get_bool("proactive", "enabled", default=True):
                return

            now = datetime.now()
            self._reset_if_new_day(now.date())

            if self._channel_count(channel) >= self._max_daily():
                return

            if self._in_quiet_hours(now.hour):
                return

            if not self._can_deliver(channel):
                if channel == "line" and self._line_bot is not None:
                    logger.info("[Proactive:line] Monthly LINE push quota reached — skipping tick.")
                return

            # ── Wishlist preempt: if a wish is due, surface it instead of
            #    rolling a random proactive. Wish-driven nudges consume the
            #    same maxDaily budget as normal proactive messages.
            if await self._maybe_send_wish(chat_id, now, channel=channel):
                return

            lo, hi = self._prob_range()
            threshold = random.uniform(lo, hi)

            # ── Soul Mate: emotional gating ──────────────────────────────────
            # Get sentiment context to adjust probability
            session_id = self._chat_session_id(chat_id, channel=channel)
            agent = self._sm.get(session_id)
            sentiment_ctx = _get_sentiment_context(agent) if agent else {}

            # ── Personal dates preempt ──────────────────────────────────────
            # Their birthday / an interview today is the one thing that must
            # never be lost to a dice roll. Quiet hours and the daily cap above
            # still apply, so it lands on the first eligible morning tick.
            if _todays_personal_dates():
                logger.info("[Proactive:%s] Personal date today — bypassing the roll.", channel)
                await self._generate_and_send(chat_id, now, sentiment_ctx, channel=channel)
                return

            # Boost probability if user seems down
            if sentiment_ctx.get("sentiment") == "negative":
                threshold *= _NEGATIVE_SENTIMENT_BOOST
                logger.debug(
                    "[Proactive:%s] Negative sentiment detected — boosting threshold to %.4f",
                    channel, threshold,
                )

            # Boost probability if long silence
            hours_since = sentiment_ctx.get("hours_since_last", 999)
            if hours_since > _LONG_SILENCE_HOURS:
                threshold *= 1.5
                logger.debug(
                    "[Proactive:%s] Long silence (%.1f h) — boosting threshold to %.4f",
                    channel, hours_since, threshold,
                )

            roll = random.random()
            if roll > threshold:
                return

            logger.info(
                "[Proactive:%s] Tick hit! (roll=%.4f <= %.4f) — sending message #%d today.",
                channel, roll, threshold, self._channel_count(channel) + 1,
            )
            await self._generate_and_send(chat_id, now, sentiment_ctx, channel=channel)
        finally:
            self._running_channels.discard(channel)
            if channel == "telegram":
                self._running_tick = False

    # ── Message generation & delivery ────────────────────────────────────────

    async def _generate_and_send(
        self,
        chat_id: int | str,
        now: datetime,
        sentiment_ctx: dict[str, Any] | None = None,
        *,
        channel: str = "telegram",
    ) -> None:
        if not self._can_deliver(channel):
            return
        session_id = self._chat_session_id(chat_id, channel=channel)
        agent = self._sm.get_or_create(session_id)
        # Built after the agent exists so it can read the affect graph for a
        # specific follow-up.
        prompt = _build_prompt(now, sentiment_ctx, agent=agent)
        loop = asyncio.get_running_loop()

        # ── Soul Mate: update proactive count for milestones ────────────────
        try:
            if hasattr(agent, "memory") and hasattr(agent.memory, "milestones"):
                data = agent.memory.milestones.get_data()
                current_pro = data.get("total_proactive_messages", 0)
                agent.memory.milestones.check_milestones(
                    proactive_count=current_pro + 1,
                )
        except Exception:
            pass

        try:
            async with self._sm.acquire(session_id):
                response = await asyncio.wait_for(
                    loop.run_in_executor(None, _proactive_chat, agent, prompt),
                    timeout=300.0,
                )
        except Exception as exc:
            logger.exception("[Proactive:%s] Generation failed: %s", channel, exc)
            return

        text = (response or "").strip()
        if not text:
            return

        try:
            sent = await self._deliver_text(channel, chat_id, text)
            if not sent:
                logger.warning("[Proactive:%s] Delivery skipped or rejected for %s", channel, chat_id)
                return
            count = self._increment_count(channel)
            _pstate.record_sent(session_id)
            logger.info(
                "[Proactive:%s] Delivered message #%d to %s.",
                channel, count, chat_id,
            )
        except Exception as exc:
            logger.error("[Proactive:%s] Delivery failed: %s", channel, exc)
            return

        # Optionally attach a selfie — gated by config probability and Seedream key.
        await self._maybe_send_selfie(chat_id, channel=channel)

    async def _maybe_send_wish(
        self, chat_id: int | str, now: datetime, *, channel: str = "telegram",
    ) -> bool:
        """If a pending wish scores high enough, surface it and return True.

        Wish-driven nudges preempt the random proactive roll, consume one of
        the maxDaily slots, and reset the wish's last_surfaced_at so it
        doesn't fire again within the cool-down window.
        """
        if not self._can_deliver(channel):
            return False
        try:
            from .wishlist import WishlistManager
        except ImportError:
            return False

        wl = WishlistManager()
        due = wl.due_now(now)
        if not due:
            return False
        wish, score = due[0]
        logger.info("[Proactive:%s] Wish '%s' due (score=%.3f)", channel, wish.text[:40], score)

        prompt = _build_wish_prompt(wish.text, now)
        session_id = self._chat_session_id(chat_id, channel=channel)
        agent = self._sm.get_or_create(session_id)
        loop = asyncio.get_running_loop()
        try:
            async with self._sm.acquire(session_id):
                response = await asyncio.wait_for(
                    loop.run_in_executor(None, _proactive_chat, agent, prompt),
                    timeout=300.0,
                )
        except Exception as exc:
            logger.exception("[Proactive:%s] Wish generation failed: %s", channel, exc)
            return False

        text = (response or "").strip()
        if not text:
            return False

        try:
            sent = await self._deliver_text(channel, chat_id, text)
            if not sent:
                return False
            count = self._increment_count(channel)
            _pstate.record_sent(session_id)
            wl.mark_surfaced(wish.id)
            logger.info(
                "[Proactive:%s] Surfaced wish #%d to %s (id=%s)",
                channel, count, chat_id, wish.id,
            )
            return True
        except Exception as exc:
            logger.error("[Proactive:%s] Wish delivery failed: %s", channel, exc)
            return False

    async def _maybe_send_selfie(self, chat_id: int | str, *, channel: str = "telegram") -> None:
        """Roll the dice on attaching a selfie after a proactive message."""
        if not self._can_deliver(channel):
            return
        try:
            from ..core.image_gen import take_selfie
            from ..core.image_gen.selfie import is_enabled
        except ImportError:
            return
        if not is_enabled():
            return
        probability = float(config.get("selfie", "proactiveProbability", default=0.15) or 0)
        if probability <= 0 or random.random() > probability:
            return

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, take_selfie)
            if channel == "line":
                if self._line_bot is not None:
                    await self._line_bot.send_photo(str(chat_id), result.path, caption=result.caption())
            elif self._telegram_bot is not None:
                await self._telegram_bot.send_photo(
                    chat_id, result.path, caption=result.caption(),
                )
            logger.info("[Proactive:%s] attached selfie %s", channel, result.path)
        except Exception as exc:
            logger.warning("[Proactive:%s] selfie attach failed: %s", channel, exc)

    # ── Registration ─────────────────────────────────────────────────────────

    def register(
        self,
        scheduler: AsyncIOScheduler,
        chat_id: int | str,
        *,
        channel: str = "telegram",
    ) -> None:
        """Register the every-5-minute tick job for *channel*."""
        job_id = "proactive_tick_line" if channel == "line" else "proactive_tick"
        scheduler.add_job(
            self._tick,
            trigger=CronTrigger(minute="*/5"),
            id=job_id,
            kwargs={"chat_id": chat_id, "channel": channel},
            replace_existing=True,
        )
        lo, hi = self._prob_range()
        q_start, q_end = self._quiet_range()
        logger.info(
            "[Proactive:%s] Registered (every 5 min, prob=%.4f–%.4f, "
            "quiet=%02d:00–%02d:00, max=%d/day).",
            channel, lo, hi, q_start, q_end, self._max_daily(),
        )

    def unregister(self, scheduler: AsyncIOScheduler, *, channel: str = "telegram") -> bool:
        """Remove the every-5-minute tick job for *channel* if scheduled."""
        job_id = "proactive_tick_line" if channel == "line" else "proactive_tick"
        if scheduler.get_job(job_id) is None:
            return False
        scheduler.remove_job(job_id)
        logger.info("[Proactive:%s] Unregistered (%s).", channel, job_id)
        return True

    def status(self) -> dict[str, Any]:
        """Return current proactive configuration and today's per-channel counts."""
        lo, hi = self._prob_range()
        q_start, q_end = self._quiet_range()
        counts: dict[str, int] = {}
        if self._today == date.today():
            counts = dict(self._today_counts)
            tg_count = self._channel_count("telegram")
            if tg_count > 0:
                counts["telegram"] = tg_count
        return {
            "enabled": config.get_bool("proactive", "enabled", default=True),
            "maxDaily": self._max_daily(),
            "quietStart": q_start,
            "quietEnd": q_end,
            "probMin": lo,
            "probMax": hi,
            "todayCounts": counts,
        }


def get_proactive_chat_id() -> int | None:
    """Determine which Telegram chat_id to send proactive messages to.

    Priority:
      1. proactive.chatId in config
      2. First entry in channels.telegram.allowedUsers
    """
    explicit = config.get_int("proactive", "chatId", default=0)
    if explicit:
        return explicit

    allowed = config.get_int_list("channels", "telegram", "allowedUsers")
    if allowed:
        return allowed[0]

    return None


def get_proactive_line_user_id() -> str | None:
    """Determine which LINE user_id to send proactive messages to.

    Priority:
      1. proactive.lineUserId (or PROACTIVE_LINE_USER_ID)
      2. channels.line.userId (auto-captured on first inbound LINE message)
      3. First entry in channels.line.allowedUsers
    """
    explicit = config.get_str("proactive", "lineUserId", env="PROACTIVE_LINE_USER_ID", default="").strip()
    if explicit:
        return explicit

    learned = config.get_str("channels", "line", "userId", default="").strip()
    if learned:
        return learned

    allowed_fn = getattr(config, "line_allowed_users", None)
    allowed = allowed_fn() if callable(allowed_fn) else config.get_list(
        "channels", "line", "allowedUsers", env="LINE_ALLOWED_USERS",
    )
    if allowed:
        first = str(allowed[0]).strip()
        if first:
            return first

    return None
