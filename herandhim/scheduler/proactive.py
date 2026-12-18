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
import json
import logging
import os
import random
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import config
from ..core import lang as _lang
from ..core import proactive_state as _pstate
from ..core import timectx
from ..core.jsonl_utils import atomic_write_json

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


def _todays_personal_dates(today: date | None = None) -> list:
    """Personal dates (their birthday, an interview…) landing today."""
    try:
        from ..core.personal_dates import PersonalDates
        return PersonalDates().today_hits(today=today)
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

    # ── Stage-aware tone (4.3) ──────────────────────────────────────────────
    stage = "just_met"
    if agent is not None:
        try:
            stage = agent.memory.relationship.get_stage()
        except Exception:
            stage = "just_met"
    if is_th:
        stage_hint = {
            "just_met": "ระดับความสัมพันธ์ตอนนี้: เพิ่งรู้จักกันใหม่ๆ — ทักทายสุภาพกึ่งกันเอง เบาๆ สดใส ไม่ต้องอ้อนหรือหึงหวง",
            "getting_close": "ระดับความสัมพันธ์ตอนนี้: คนคุย/กำลังจีบกัน — ทักแบบแอบเขิน หยอดหรือแซวเบาๆ ให้ดูน่าคุยต่อ",
            "dating": "ระดับความสัมพันธ์ตอนนี้: เป็นแฟนกันแล้ว — ทักแบบแฟนที่คิดถึงและใส่ใจ ใช้คำเรียกหรืออ้อนได้ตามธรรมชาติ",
            "deeply_bonded": "ระดับความสัมพันธ์ตอนนี้: สนิทใจกันมาก — ทักแบบเป็นกันเองสุดๆ สั้น อบอุ่น รู้ใจกัน",
        }.get(stage, "")
    elif is_cn:
        stage_hint = {
            "just_met": "当前关系阶段：刚认识 — 友好自然地打招呼，不要过度粘人或吃醋。",
            "getting_close": "当前关系阶段：暧昧升温中 — 可以轻松调侃、带点小心动。",
            "dating": "当前关系阶段：热恋伴侣 — 自然表达思念和关心，可以撒娇。",
            "deeply_bonded": "当前关系阶段：深度依恋 — 像老夫老妻般松弛自然、默契满满。",
        }.get(stage, "")
    else:
        stage_hint = {
            "just_met": "Relationship stage: JUST MET — keep it light, friendly, curious, not clingy or jealous.",
            "getting_close": "Relationship stage: GETTING CLOSE — warm, playful, subtle flirting.",
            "dating": "Relationship stage: DATING — affectionate partner energy, warm and personal.",
            "deeply_bonded": "Relationship stage: DEEPLY BONDED — effortless intimacy and shared shorthand.",
        }.get(stage, "")
    if stage_hint:
        sentiment_instruction = (stage_hint + "\n" + sentiment_instruction).strip()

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
    date_hits = _todays_personal_dates(today=now.date())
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
            "像在微信上打字，默认发1段短消息（10-50字，不要用空行分段）；"
            "只有明显换话题或很兴奋时才偶尔发2段。"
            "直接发消息内容，不要有任何前缀、解释或引号。"
        )
        return "\n".join(parts)

    if is_th:
        weekday = _WEEKDAYS_TH[now.weekday()]
        hint = _TIME_HINTS_TH[slot]
        parts = [
            f"ตอนนี้เป็น{weekday} เวลา {time_str} — {hint}",
            "เธออยากทักแชทหาอีกฝ่ายก่อนเพื่อชวนคุย",
        ]
        if sentiment_instruction:
            parts.append(sentiment_instruction)
        if extra_block:
            parts.append(extra_block)
        parts.append(
            "พิมพ์ให้เหมือนแชท LINE/แชทจริง: **ค่าเริ่มต้นคือส่ง 1 ฟองสั้นๆ จบในย่อหน้าเดียว (ห้ามเว้นบรรทัดว่าง `\\n\\n`)** "
            "ประมาณ 15–80 ตัวอักษร (แยก 2 ฟองเฉพาะตอนเปลี่ยนจังหวะหรือมีเรื่องเล่าต่อจริงๆ ไม่ต้องแต่งประโยคแถม) "
            "ส่งเฉพาะเนื้อหาข้อความเลย ห้ามใส่คำนำ คำอธิบาย หรือเครื่องหมายคำพูด"
        )
        return "\n".join(parts)

    weekday = _WEEKDAYS_EN[now.weekday()]
    hint = _TIME_HINTS_EN[slot]
    parts = [
        f"It's {weekday} {time_str} — {hint}.",
        "You want to text them first to start a conversation.",
    ]
    if sentiment_instruction:
        parts.append(sentiment_instruction)
    if extra_block:
        parts.append(extra_block)
    parts.append(
        "Text like you're on iMessage: default to 1 short paragraph (15–90 characters, no blank line); "
        "only split into 2 paragraphs when genuinely shifting tone or adding a distinct thought. "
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


# ── Unified Proactive Queue, Hard Gates & D-Reflection (6.3) ─────────────────

_DRAFT_TTL_HOURS = 24
_DRAFTS_LOCK = threading.RLock()


@dataclass
class ProactiveCandidate:
    """A single candidate topic queued for the Unified Proactive Gate."""

    id: str
    source: str  # personal_date | delayed_callback | wishlist | mini_arc | unfinished_thread | checkin
    topic: str
    prompt_hint: str
    priority: int
    urgency: float = 0.5
    allow_when_busy: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _drafts_path() -> Path:
    return config.HERANDHIM_HOME / "context" / "proactive_drafts.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_json(path, payload)


def load_proactive_drafts(now: datetime | None = None) -> list[ProactiveCandidate]:
    """Load non-expired deferred proactive candidates from ``proactive_drafts.json``."""
    with _DRAFTS_LOCK:
        p = _drafts_path()
        if not p.is_file():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
        except (OSError, json.JSONDecodeError, ValueError):
            return []

        cur = (now or timectx.now_in_bot_tz()).replace(tzinfo=None)
        cutoff = cur - timedelta(hours=_DRAFT_TTL_HOURS)
        out: list[ProactiveCandidate] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            created_raw = str(item.get("created_at") or "")
            if created_raw:
                try:
                    created_dt = datetime.fromisoformat(created_raw).replace(tzinfo=None)
                    if created_dt < cutoff:
                        continue
                except ValueError:
                    pass
            cid = str(item.get("id") or "").strip()
            src = str(item.get("source") or "").strip()
            if not cid or not src:
                continue
            out.append(
                ProactiveCandidate(
                    id=cid,
                    source=src,
                    topic=str(item.get("topic") or ""),
                    prompt_hint=str(item.get("prompt_hint") or ""),
                    priority=int(item.get("priority") or 40),
                    urgency=float(item.get("urgency") or 0.5),
                    allow_when_busy=bool(item.get("allow_when_busy", False)),
                    metadata=dict(item.get("metadata") or {}),
                )
            )
        return out


def save_proactive_drafts(
    candidates: list[ProactiveCandidate],
    *,
    now: datetime | None = None,
) -> None:
    """Persist meaningful deferred candidates (excluding plain check-ins) with 24h TTL."""
    cur = (now or timectx.now_in_bot_tz()).replace(tzinfo=None)
    with _DRAFTS_LOCK:
        existing = {d.id: d for d in load_proactive_drafts(now=cur)}
        for c in candidates:
            if c.source == "checkin":
                continue
            existing[c.id] = c

        rows: list[dict[str, Any]] = []
        for c in sorted(existing.values(), key=lambda x: x.priority, reverse=True)[:12]:
            d = c.to_dict()
            d["created_at"] = cur.isoformat(timespec="seconds")
            rows.append(d)
        _atomic_write_json(_drafts_path(), rows)


def remove_proactive_draft(candidate_id: str) -> None:
    """Remove a delivered or skipped candidate from ``proactive_drafts.json``."""
    with _DRAFTS_LOCK:
        p = _drafts_path()
        if not p.is_file():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
        except (OSError, json.JSONDecodeError, ValueError):
            return
        filtered = [r for r in raw if isinstance(r, dict) and r.get("id") != candidate_id]
        _atomic_write_json(p, filtered)


def evaluate_hard_gates(
    candidate: ProactiveCandidate,
    *,
    session_id: str,
    now: datetime,
    quiet_range: tuple[int, int],
    max_daily: int,
    stage: str = "getting_close",
    companion_availability: str = "free",
    can_deliver: bool = True,
    enabled: bool = True,
    presence: _pstate.UserPresenceStore | None = None,
    channel_today_count: int = 0,
    base_min_gap_minutes: float = 90.0,
    focus_quiet_active: bool = False,
) -> tuple[bool, str]:
    """Enforce code-level hard gates before any proactive LLM generation or push.

    Returns ``(allowed, reason_code)``.
    """
    if not enabled:
        return False, "proactive_disabled"

    q_start, q_end = quiet_range
    if q_start <= q_end:
        in_quiet = q_start <= now.hour < q_end
    else:
        in_quiet = now.hour >= q_start or now.hour < q_end
    if in_quiet:
        return False, "quiet_hours"

    if not can_deliver:
        return False, "channel_cannot_deliver"

    if focus_quiet_active and candidate.source not in ("co_experience", "personal_date"):
        return False, "co_experience_focus_quiet"

    avail = str(companion_availability or "free").strip().lower()
    if avail == "sleeping":
        return False, "companion_sleeping"
    if avail in ("busy", "commuting") and not candidate.allow_when_busy:
        return False, f"companion_{avail}"

    store = presence or _pstate.get_presence_store()
    sent_24h = max(channel_today_count, store.sent_in_last_24h(session_id, now=now))
    effective_cap = max_daily
    if stage == "just_met" and candidate.source != "personal_date":
        effective_cap = min(max_daily, 2)
    if sent_24h >= effective_cap:
        return False, "daily_cap_reached"

    sec_since = store.seconds_since_last_sent(session_id, now=now)
    if sec_since is not None:
        if candidate.source == "co_experience":
            required_gap_sec = 5.0 * 60.0
        elif candidate.source in ("personal_date", "delayed_callback"):
            required_gap_sec = 20.0 * 60.0
        else:
            required_gap_sec = store.effective_min_gap_minutes(
                session_id, base_min_gap=base_min_gap_minutes,
            ) * 60.0
        if sec_since < required_gap_sec:
            return False, "min_gap_backoff"

    streak = store.get_ignore_streak(session_id)
    if candidate.source in ("checkin", "scheduled_selfie"):
        if streak >= 3:
            return False, "ignore_streak_paused"
    if candidate.source == "checkin":
        if not store.likely_active(session_id, now.hour, now=now):
            return False, "user_unlikely_active"

    return True, "ok"


def select_best_candidate_d_reflection(
    provider: Any,
    candidates: list[ProactiveCandidate],
    context: dict[str, Any],
) -> dict[str, Any]:
    """D-Reflection editorial layer: pick best candidate, defer to draft, or skip.

    Falls back deterministically to the highest-priority candidate when
    ``proactive.dReflection`` is disabled, ``provider`` is missing, or the
    editorial LLM call returns invalid JSON.
    """
    if not candidates:
        return {"action": "skip", "selected_id": "", "reason": "no_candidates"}

    ordered = sorted(candidates, key=lambda c: (c.priority, c.urgency), reverse=True)
    top = ordered[0]

    if provider is None or not config.proactive_d_reflection():
        return {"action": "send", "selected_id": top.id, "reason": "deterministic_top"}

    cand_lines = [
        f"- id={c.id} | source={c.source} | priority={c.priority} | topic={c.topic[:60]} | hint={c.prompt_hint[:90]}"
        for c in ordered[:6]
    ]
    prompt = (
        "You are a thoughtful editorial gate deciding whether an AI companion should "
        "send a proactive push message RIGHT NOW, defer it as a draft, or skip it.\n"
        f"Context: time={context.get('time', '')}, stage={context.get('stage', '')}, "
        f"companion_activity={context.get('companion_activity', '')} ({context.get('companion_availability', 'free')}), "
        f"user_ignore_streak={context.get('ignore_streak', 0)}, "
        f"sent_last_24h={context.get('sent_last_24h', 0)}/{context.get('max_daily', 6)}.\n"
        "Candidates:\n" + "\n".join(cand_lines) + "\n\n"
        'Return JSON ONLY: {"action": "send" | "defer" | "skip", "selected_id": "<id>", "reason": "<short>"}\n'
        "Rules: prefer 'send' for personal_date/delayed_callback/high-value items; "
        "'defer' if timing is weak and saving a push quota slot is wiser; 'skip' only if redundant."
    )
    try:
        resp = provider.chat(messages=[{"role": "user", "content": prompt}], tools=[])
        raw = (resp.choices[0].message.content or "").strip()
        if "{" in raw and "}" in raw:
            raw = raw[raw.find("{") : raw.rfind("}") + 1]
        data = json.loads(raw)
        action = str(data.get("action") or "send").strip().lower()
        if action not in ("send", "defer", "skip"):
            action = "send"
        sel_id = str(data.get("selected_id") or "").strip()
        valid_ids = {c.id for c in ordered}
        if sel_id not in valid_ids:
            sel_id = "" if action == "skip" else top.id
        return {
            "action": action,
            "selected_id": sel_id,
            "reason": str(data.get("reason") or "")[:120],
        }
    except Exception:
        return {"action": "send", "selected_id": top.id, "reason": "fallback_top"}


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

    def _prepare_line_proactive_text(
        self,
        chat_id: int | str,
        text: str,
        *,
        agent: Any = None,
    ) -> str:
        """Collapse unnecessary multi-bubble proactive LINE text and sync history."""
        if not text:
            return text
        try:
            from collections import deque as _deque
            from ..core.humanize import (
                split_burst,
                sync_last_assistant_message,
                vary_bubble_rhythm,
            )

            parts = [p for p in split_burst(text) if p.strip()]
            if len(parts) > 1:
                recent: list[int] = []
                tracker = getattr(self._line_bot, "_delivery_cadence", None)
                sid = self._chat_session_id(chat_id, channel="line")
                recent_fn = getattr(tracker, "recent_bubble_counts", None) if tracker is not None else None
                if callable(recent_fn):
                    raw_recent = recent_fn(sid)
                    if isinstance(raw_recent, (list, tuple, _deque)):
                        recent = [int(x) for x in raw_recent]
                adjusted = vary_bubble_rhythm(
                    parts,
                    recent,
                    is_thai=_lang.is_thai(),
                    user_short_turn=True,
                )
                if len(adjusted) == 1:
                    collapsed = adjusted[0]
                    sync_last_assistant_message(agent, collapsed)
                    return collapsed
        except Exception:
            pass
        return text

    def _record_line_proactive_cadence(self, chat_id: int | str, text: str) -> None:
        """Record a sent proactive LINE message in the bot's DeliveryCadenceTracker."""
        if self._line_bot is None:
            return
        try:
            rec_fn = getattr(self._line_bot, "record_proactive_cadence", None)
            if callable(rec_fn):
                rec_fn(str(chat_id), text)
                return
            tracker = getattr(self._line_bot, "_delivery_cadence", None)
            if tracker is not None and callable(getattr(tracker, "record_turn_delivery", None)):
                from ..core.humanize import ends_with_emoji, split_burst

                sid = self._chat_session_id(chat_id, channel="line")
                parts = [p for p in split_burst(text) if p.strip()]
                if callable(getattr(tracker, "begin_turn", None)):
                    tracker.begin_turn(sid)
                tracker.record_turn_delivery(
                    sid,
                    bubble_count=len(parts) if parts else 1,
                    ended_with_emoji=bool(parts and ends_with_emoji(parts[-1])),
                )
        except Exception:
            pass

    async def _deliver_text(self, channel: str, chat_id: int | str, text: str) -> bool:
        if channel == "line":
            if self._line_bot is None:
                return False
            return bool(await self._line_bot.send_message(str(chat_id), text))
        if self._telegram_bot is None:
            return False
        await self._telegram_bot.send_message(chat_id, text)
        return True

    async def _deliver_photo(
        self,
        channel: str,
        chat_id: int | str,
        photo_path: str,
        caption: str = "",
    ) -> bool:
        if not photo_path or not os.path.isfile(photo_path):
            return False
        if channel == "line":
            if self._line_bot is None:
                return False
            return bool(await self._line_bot.send_photo(str(chat_id), photo_path, caption=caption))
        if self._telegram_bot is None:
            return False
        await self._telegram_bot.send_photo(chat_id, photo_path, caption=caption)
        return True

    async def _deliver_voice(
        self,
        channel: str,
        chat_id: int | str,
        clip: Any,
        caption: str = "",
    ) -> bool:
        if clip is None or not getattr(clip, "data", None):
            return False
        if channel == "line":
            if self._line_bot is None:
                return False
            sender = getattr(self._line_bot, "send_voice_bytes", None)
            if callable(sender):
                return bool(await sender(str(chat_id), clip.data, clip.format, caption=caption))
            return False
        if self._telegram_bot is None:
            return False
        if not getattr(clip, "telegram_ready", False):
            return False
        await self._telegram_bot.send_voice(chat_id, clip.data, caption=caption)
        return True

    def _collect_candidates(
        self,
        session_id: str,
        now: datetime,
        sentiment_ctx: dict[str, Any],
        agent: Any,
        *,
        roll_value: float,
        threshold: float,
        bot_now: datetime | None = None,
    ) -> list[ProactiveCandidate]:
        """Aggregate proactive candidates from all subsystems into one unified queue.

        *now* is the user's local clock (for personal dates, couple rituals,
        quiet hours, and prompt greetings).  *bot_now* is the companion's local
        clock (for life-sim schedules, delayed callbacks, drafts, and stores
        timestamped in ``bot_tz``); defaults to *now* when omitted.
        """
        user_now = now
        b_now = bot_now or user_now
        candidates: dict[str, ProactiveCandidate] = {}

        # 1. Personal dates (birthdays, interviews, anniversaries)
        date_hits = _todays_personal_dates(today=user_now.date())
        if date_hits:
            labels = "; ".join(h.label for h in date_hits[:2])
            candidates["personal_date:today"] = ProactiveCandidate(
                id="personal_date:today",
                source="personal_date",
                topic=labels,
                prompt_hint=f"Today is {labels} — reach out specifically about this.",
                priority=100,
                urgency=1.0,
                allow_when_busy=True,
            )

        # 2. Delayed callbacks queued during Busy Mode (6.1)
        try:
            from ..core import life_sim as _life_sim
            for cb in _life_sim.get_due_callbacks(b_now, session_id=session_id):
                cid = f"callback:{cb.id}"
                candidates[cid] = ProactiveCandidate(
                    id=cid,
                    source="delayed_callback",
                    topic=cb.topic_summary,
                    prompt_hint=(
                        f"You're free now after being busy earlier. Circle back warmly on "
                        f"what they texted about earlier: '{cb.topic_summary}'."
                    ),
                    priority=85,
                    urgency=0.85,
                    allow_when_busy=False,
                    metadata={"callback_id": cb.id},
                )
        except Exception:
            pass

        # 2.5 Co-Experience focus/media check-ins (8.3)
        try:
            from ..core.co_experience import CoExperienceStore
            for co_s in CoExperienceStore().due_check_ins(b_now, session_id=session_id):
                cid = f"co_exp:{co_s.id}"
                if co_s.mode == "focus":
                    hint = (
                        f"Focus round #{co_s.round_num} ('{co_s.title}', {co_s.duration_minutes}m) just finished! "
                        "Check in gently — congratulate them, remind them to drink water/stretch, and ask if they want a break or another round."
                    )
                else:
                    hint = (
                        f"Your shared {co_s.mode.replace('_', ' ')} ('{co_s.title}') wrapped up — "
                        "drop a quick casual reaction or ask how they liked it."
                    )
                candidates[cid] = ProactiveCandidate(
                    id=cid,
                    source="co_experience",
                    topic=co_s.title[:80],
                    prompt_hint=hint,
                    priority=92,
                    urgency=0.95,
                    allow_when_busy=True,
                    metadata={"co_id": co_s.id, "mode": co_s.mode, "title": co_s.title},
                )
        except Exception:
            pass

        # 3. Micro Follow-ups (8.1) & Wishlist items due now
        try:
            from ..core.personal_dates import PersonalDates
            for mf in PersonalDates().due_followups(b_now):
                cid = f"followup_date:{mf.id}"
                note_part = f" ({mf.note})" if mf.note else ""
                candidates[cid] = ProactiveCandidate(
                    id=cid,
                    source="micro_followup",
                    topic=mf.label[:80],
                    prompt_hint=(
                        f"Follow up naturally on their recent {mf.kind}: '{mf.label}'{note_part}. "
                        "Ask warmly how it went or how they're feeling now — like a caring partner who remembered."
                    ),
                    priority=80,
                    urgency=0.85,
                    allow_when_busy=False,
                    metadata={"followup_type": "personal_date", "date_id": mf.id, "label": mf.label},
                )
        except Exception:
            pass

        try:
            from .wishlist import WishlistManager
            wl = WishlistManager()
            due_mf = wl.due_followups(b_now)
            if due_mf:
                mf_w = due_mf[0]
                cid = f"followup_wish:{mf_w.id}"
                candidates[cid] = ProactiveCandidate(
                    id=cid,
                    source="micro_followup",
                    topic=mf_w.text[:80],
                    prompt_hint=(
                        f"Earlier they mentioned craving/wanting: '{mf_w.text}'. "
                        "Check in playfully whether they ended up getting/doing it yet."
                    ),
                    priority=76,
                    urgency=0.8,
                    allow_when_busy=False,
                    metadata={"followup_type": "wishlist", "wish_id": mf_w.id, "wish_text": mf_w.text},
                )
            due = wl.due_now(b_now)
            for wish, score in due:
                if f"followup_wish:{wish.id}" in candidates:
                    continue
                cid = f"wish:{wish.id}"
                candidates[cid] = ProactiveCandidate(
                    id=cid,
                    source="wishlist",
                    topic=wish.text[:80],
                    prompt_hint=wish.text,
                    priority=75,
                    urgency=min(1.0, float(score)),
                    allow_when_busy=False,
                    metadata={"wish_id": wish.id, "wish_text": wish.text},
                )
                break
        except Exception:
            pass

        # 3.5 Couple Rituals (8.2) — anchored to the user's clock (lunch, bedtime…)
        stage_now = "getting_close"
        if agent is not None:
            try:
                stage_now = agent.memory.relationship.get_stage()
            except Exception:
                stage_now = "getting_close"

        if agent is not None and hasattr(agent, "memory") and hasattr(agent.memory, "couple_culture"):
            try:
                due_rituals = agent.memory.couple_culture.due_rituals(
                    user_now,
                    stage=stage_now,
                    auto_seed_if_empty=True,
                    is_thai=_lang.is_thai(),
                )
                for rit in due_rituals[:2]:
                    cid = f"ritual:{rit.id}"
                    candidates[cid] = ProactiveCandidate(
                        id=cid,
                        source="couple_ritual",
                        topic=rit.name[:80],
                        prompt_hint=rit.prompt_hint,
                        priority=72,
                        urgency=0.75,
                        allow_when_busy=False,
                        metadata={"ritual_id": rit.id, "ritual_name": rit.name},
                    )
            except Exception:
                pass

        # 4. Companion Personal Mini-Arcs (6.2), Throwbacks (8.3), Thought-of-You (8.4), & Threads
        is_special_today = bool(date_hits)
        if agent is not None and hasattr(agent, "memory") and hasattr(agent.memory, "milestones"):
            try:
                spec, _ = agent.memory.milestones.is_special_day(today=user_now.date())
                is_special_today = is_special_today or bool(spec)
            except Exception:
                pass

        if stage_now != "just_met" and (is_special_today or roll_value <= min(1.0, threshold * 1.5)):
            try:
                from ..core.image_gen.photo_album import PhotoAlbum
                tb_list = PhotoAlbum().throwback_candidates(
                    now=b_now,
                    min_age_days=7 if is_special_today else 14,
                    cooldown_days=30,
                )
                if tb_list:
                    tb = tb_list[0]
                    tb_id = str(tb.get("id") or tb.get("filename") or "")
                    tb_cap = str(tb.get("caption") or (tb.get("scene") or {}).get("activity") or "this moment")
                    tb_date = str(tb.get("timestamp") or "")[:10]
                    cid = f"throwback:{tb_id}"
                    candidates[cid] = ProactiveCandidate(
                        id=cid,
                        source="photo_throwback",
                        topic=tb_cap[:80],
                        prompt_hint=(
                            f"You're looking back at an old saved photo from {tb_date}: '{tb_cap}'. "
                            "Write a warm, nostalgic 1-line caption to send WITH this throwback photo."
                        ),
                        priority=88 if is_special_today else 58,
                        urgency=0.85 if is_special_today else 0.55,
                        allow_when_busy=False,
                        metadata={"photo_id": tb_id, "photo_path": str(tb.get("path") or ""), "caption": tb_cap},
                    )
            except Exception:
                pass

        if agent is not None and stage_now != "just_met" and roll_value <= min(1.0, threshold * 1.8):
            try:
                from ..core.thought_of_you import discover_thought_of_you
                toy = discover_thought_of_you(agent, is_thai=_lang.is_thai(), now=b_now)
                if toy:
                    candidates[toy["id"]] = ProactiveCandidate(
                        id=toy["id"],
                        source="thought_of_you",
                        topic=toy["interest"][:80],
                        prompt_hint=toy["prompt_hint"],
                        priority=52,
                        urgency=0.55,
                        allow_when_busy=False,
                        metadata={"interest_key": toy["interest_key"], "query": toy["query"]},
                    )
            except Exception:
                pass

        # 4. Companion Personal Mini-Arcs (6.2) & Unfinished emotional threads (prob-gated)
        if roll_value <= min(1.0, threshold * 2.5):
            try:
                from ..core.life_world import MiniArcStore
                for item in MiniArcStore().get_proactive_candidates():
                    cid = str(item.get("id") or "")
                    if cid and cid not in candidates:
                        candidates[cid] = ProactiveCandidate(
                            id=cid,
                            source="mini_arc",
                            topic=str(item.get("topic") or ""),
                            prompt_hint=str(item.get("prompt_hint") or ""),
                            priority=int(item.get("priority") or 60),
                            urgency=float(item.get("urgency") or 0.6),
                            allow_when_busy=False,
                            metadata={"arc_id": item.get("arc_id", "")},
                        )
            except Exception:
                pass

            if agent is not None:
                try:
                    from ..core.humanize import open_thread
                    thread = open_thread(agent)
                    if thread:
                        candidates["thread:recent"] = ProactiveCandidate(
                            id="thread:recent",
                            source="unfinished_thread",
                            topic=thread[:80],
                            prompt_hint=f"Follow up naturally on their recent event: {thread}",
                            priority=55,
                            urgency=0.6,
                            allow_when_busy=False,
                        )
                except Exception:
                    pass

        # 5. Saved deferred drafts (within 24h TTL)
        for draft in load_proactive_drafts(now=b_now):
            if draft.id not in candidates:
                candidates[draft.id] = draft

        # 6. General probabilistic check-in
        if roll_value <= threshold:
            candidates["checkin:general"] = ProactiveCandidate(
                id="checkin:general",
                source="checkin",
                topic="casual check-in",
                prompt_hint="Casual everyday check-in tailored to current time, mood, and relationship stage.",
                priority=30,
                urgency=0.35,
                allow_when_busy=False,
            )

        return list(candidates.values())

    @staticmethod
    def _build_candidate_prompt(
        candidate: ProactiveCandidate,
        now: datetime,
        sentiment_ctx: dict[str, Any] | None,
        agent: Any,
    ) -> str:
        if candidate.source == "wishlist":
            wish_text = str(candidate.metadata.get("wish_text") or candidate.prompt_hint or candidate.topic)
            return _build_wish_prompt(wish_text, now)
        if candidate.source == "photo_throwback":
            cap = str(candidate.metadata.get("caption") or candidate.topic)
            if _lang.is_thai():
                return (
                    f"เธอกำลังจะส่งรูปความทรงจำเก่าๆ นี้กลับไปให้แฟนดู ({cap})\n"
                    "เขียนแคปชันสั้นๆ อบอุ่นๆ 1 ประโยคแนบไปกับรูป เหมือนจู่ๆ เปิดอัลบั้มเจอแล้วยิ้ม (ห้ามใส่คำนำหรือเครื่องหมายคำพูด)"
                )
            if _lang.is_chinese():
                return (
                    f"你正准备把这张旧照片发给对方一起回忆（{cap}）。\n"
                    "写一句简短温暖的配文随照片一起发出去，像突然翻相册翻到一样（不要引号或前缀）。"
                )
            return (
                f"You're about to send this saved throwback photo to reminisce ({cap}).\n"
                "Write ONE warm, casual caption line to ship with the photo (no prefix, no quotes)."
            )
        if candidate.source in (
            "delayed_callback",
            "mini_arc",
            "micro_followup",
            "couple_ritual",
            "co_experience",
            "thought_of_you",
        ):
            time_str = now.strftime("%H:%M")
            if _lang.is_thai():
                weekday = _WEEKDAYS_TH[now.weekday()]
                return (
                    f"ตอนนี้เป็น{weekday} เวลา {time_str}\n"
                    f"{candidate.prompt_hint}\n"
                    "พิมพ์เหมือนแชท LINE คุยกับแฟนตามปกติ โดยค่าเริ่มต้นส่งแค่ 1 ฟองสั้นๆ จบในย่อหน้าเดียว (ไม่เว้นบรรทัดว่าง) "
                    "แยก 2 ฟองเฉพาะตอนเปลี่ยนจังหวะจริงๆ ส่งเฉพาะเนื้อหาข้อความเลย"
                )
            if _lang.is_chinese():
                weekday = _WEEKDAYS_ZH[now.weekday()]
                return (
                    f"现在是{weekday} {time_str}。\n"
                    f"{candidate.prompt_hint}\n"
                    "像微信聊天一样自然发1段短消息（默认不分段，仅在明显换话题时偶尔分2段），不要前缀或解释。"
                )
            weekday = _WEEKDAYS_EN[now.weekday()]
            return (
                f"It's {weekday} {time_str}.\n"
                f"{candidate.prompt_hint}\n"
                "Text naturally as 1 short paragraph by default (no blank line; split into 2 only for a genuine beat shift). "
                "Output only the message content."
            )
        return _build_prompt(now, sentiment_ctx, agent=agent)

    async def _tick(
        self,
        chat_id: int | str,
        channel: str = "telegram",
        *,
        now: datetime | None = None,
        allow_any_channel: bool = False,
    ) -> None:
        """Called every 5 minutes by APScheduler via Unified Hard Gates + D-Reflection."""
        if channel in self._running_channels or (channel == "telegram" and self._running_tick):
            logger.debug("[Proactive:%s] Previous tick still running — skipping.", channel)
            return
        self._running_channels.add(channel)
        if channel == "telegram":
            self._running_tick = True
        try:
            if not config.get_bool("proactive", "enabled", default=True):
                return
            if not allow_any_channel and not config.proactive_channel_allowed(channel):
                logger.debug(
                    "[Proactive:%s] Skipped — primaryChannel=%s",
                    channel, config.proactive_primary_channel(),
                )
                return

            user_now, bot_now = timectx.resolve_user_and_bot_now(now)
            self._reset_if_new_day(user_now.date())

            if self._channel_count(channel) >= self._max_daily():
                return

            if self._in_quiet_hours(user_now.hour):
                return

            if not self._can_deliver(channel):
                if channel == "line" and self._line_bot is not None:
                    logger.info("[Proactive:line] Monthly LINE push quota reached — skipping tick.")
                return

            session_id = self._chat_session_id(chat_id, channel=channel)
            agent = self._sm.get(session_id)
            sentiment_ctx = _get_sentiment_context(agent) if agent else {}

            lo, hi = self._prob_range()
            threshold = random.uniform(lo, hi)
            if sentiment_ctx.get("sentiment") == "negative":
                threshold *= _NEGATIVE_SENTIMENT_BOOST
            if sentiment_ctx.get("hours_since_last", 999) > _LONG_SILENCE_HOURS:
                threshold *= 1.5
            roll_value = random.random()

            candidates = self._collect_candidates(
                session_id,
                user_now,
                sentiment_ctx,
                agent,
                roll_value=roll_value,
                threshold=threshold,
                bot_now=bot_now,
            )
            if not candidates:
                return

            # Companion availability (6.1) + Relationship stage (4.3)
            companion_status: dict[str, Any] = {}
            try:
                from ..core import life_sim as _life_sim
                companion_status = _life_sim.get_current_activity(bot_now)
            except Exception:
                companion_status = {"availability": "free", "activity": ""}
            avail = str(companion_status.get("availability") or "free")

            stage = "getting_close"
            if agent is not None:
                try:
                    stage = agent.memory.relationship.get_stage()
                except Exception:
                    stage = "getting_close"

            presence = _pstate.get_presence_store()
            quiet_range = self._quiet_range()
            max_daily = self._max_daily()
            today_cnt = self._channel_count(channel)

            focus_quiet = False
            try:
                from ..core.co_experience import CoExperienceStore
                focus_quiet = CoExperienceStore().is_quiet_focus_active(session_id, now=bot_now)
            except Exception:
                focus_quiet = False

            eligible: list[ProactiveCandidate] = []
            for cand in candidates:
                allowed, reason = evaluate_hard_gates(
                    cand,
                    session_id=session_id,
                    now=user_now,
                    quiet_range=quiet_range,
                    max_daily=max_daily,
                    stage=stage,
                    companion_availability=avail,
                    can_deliver=True,
                    enabled=True,
                    presence=presence,
                    channel_today_count=today_cnt,
                    focus_quiet_active=focus_quiet,
                )
                if allowed:
                    eligible.append(cand)
                else:
                    logger.debug(
                        "[Proactive:%s] Hard gate blocked %s (%s)",
                        channel, cand.id, reason,
                    )

            if not eligible:
                # Defer worthy non-checkin candidates (e.g. while sleeping/busy) without spending push quota
                save_proactive_drafts(candidates, now=bot_now)
                return

            # D-Reflection Editorial Gate
            provider = getattr(agent, "provider", None) if agent is not None else None
            decision = select_best_candidate_d_reflection(
                provider,
                eligible,
                {
                    "time": user_now.strftime("%H:%M"),
                    "stage": stage,
                    "companion_activity": companion_status.get("activity", ""),
                    "companion_availability": avail,
                    "ignore_streak": presence.get_ignore_streak(session_id),
                    "sent_last_24h": max(today_cnt, presence.sent_in_last_24h(session_id, now=user_now)),
                    "max_daily": max_daily,
                },
            )
            action = decision.get("action", "send")
            selected_id = decision.get("selected_id", "")

            if action == "defer":
                save_proactive_drafts(eligible, now=bot_now)
                logger.info("[Proactive:%s] D-Reflection deferred candidates to drafts.", channel)
                return
            if action == "skip":
                if selected_id:
                    remove_proactive_draft(selected_id)
                logger.info("[Proactive:%s] D-Reflection skipped tick (%s).", channel, decision.get("reason", ""))
                return

            chosen = next((c for c in eligible if c.id == selected_id), eligible[0])
            target_agent = agent or self._sm.get_or_create(session_id)
            prompt = self._build_candidate_prompt(chosen, user_now, sentiment_ctx, target_agent)

            logger.info(
                "[Proactive:%s] Delivering candidate %s (source=%s, message #%d today).",
                channel, chosen.id, chosen.source, today_cnt + 1,
            )
            delivered = await self._generate_and_send(
                chat_id,
                user_now,
                sentiment_ctx,
                channel=channel,
                prompt_override=prompt,
                candidate=chosen,
                bot_now=bot_now,
            )
            if delivered:
                remove_proactive_draft(chosen.id)
                remaining = [c for c in eligible if c.id != chosen.id and c.source != "checkin"]
                if remaining:
                    save_proactive_drafts(remaining, now=bot_now)
                if chosen.source == "wishlist":
                    try:
                        from .wishlist import WishlistManager
                        wish_id = str(chosen.metadata.get("wish_id") or "")
                        if wish_id:
                            WishlistManager().mark_surfaced(wish_id)
                    except Exception:
                        pass
                elif chosen.source == "delayed_callback":
                    try:
                        from ..core import life_sim as _life_sim
                        cb_id = str(chosen.metadata.get("callback_id") or "")
                        if cb_id:
                            _life_sim.mark_callback_delivered(cb_id)
                    except Exception:
                        pass
                elif chosen.source == "micro_followup":
                    try:
                        ftype = str(chosen.metadata.get("followup_type") or "")
                        if ftype == "personal_date":
                            from ..core.personal_dates import PersonalDates
                            did = str(chosen.metadata.get("date_id") or "")
                            if did:
                                PersonalDates().mark_checked_in(did, now=bot_now)
                        elif ftype == "wishlist":
                            from .wishlist import WishlistManager
                            wid = str(chosen.metadata.get("wish_id") or "")
                            if wid:
                                WishlistManager().mark_surfaced(wid)
                    except Exception:
                        pass
                elif chosen.source == "couple_ritual":
                    try:
                        rid = str(chosen.metadata.get("ritual_id") or "")
                        if rid and hasattr(target_agent, "memory") and hasattr(target_agent.memory, "couple_culture"):
                            target_agent.memory.couple_culture.mark_ritual_triggered(rid, now=user_now)
                    except Exception:
                        pass
                elif chosen.source == "co_experience":
                    try:
                        from ..core.co_experience import CoExperienceStore
                        coid = str(chosen.metadata.get("co_id") or "")
                        if coid:
                            CoExperienceStore().mark_check_in_sent(coid, now=bot_now)
                    except Exception:
                        pass
                elif chosen.source == "photo_throwback":
                    try:
                        from ..core.image_gen.photo_album import PhotoAlbum
                        pid = str(chosen.metadata.get("photo_id") or chosen.metadata.get("photo_path") or "")
                        if pid:
                            PhotoAlbum().mark_throwback_sent(pid, now=bot_now)
                    except Exception:
                        pass
                elif chosen.source == "thought_of_you":
                    try:
                        from ..core.thought_of_you import ThoughtOfYouStore
                        ikey = str(chosen.metadata.get("interest_key") or "")
                        if ikey:
                            ThoughtOfYouStore().mark_surfaced(ikey, now=bot_now)
                    except Exception:
                        pass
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
        prompt_override: str | None = None,
        candidate: ProactiveCandidate | None = None,
        bot_now: datetime | None = None,
    ) -> bool:
        if not self._can_deliver(channel):
            return False
        b_now = bot_now or now
        session_id = self._chat_session_id(chat_id, channel=channel)
        agent = self._sm.get_or_create(session_id)
        # Built after the agent exists so it can read the affect graph for a
        # specific follow-up.
        prompt = prompt_override or _build_prompt(now, sentiment_ctx, agent=agent)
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
            return False

        text = (response or "").strip()
        if not text:
            return False

        sent = False
        try:
            # 8.3 Photo throwback delivery
            if candidate is not None and candidate.source == "photo_throwback":
                photo_path = str(candidate.metadata.get("photo_path") or "")
                if photo_path and os.path.isfile(photo_path):
                    sent = await self._deliver_photo(channel, chat_id, photo_path, caption=text)

            # 8.4 Emotional voice surprise delivery on special moments
            if not sent and (candidate is None or candidate.source != "photo_throwback"):
                try:
                    from ..core import tts as _tts
                    stage = "dating"
                    try:
                        stage = agent.memory.relationship.get_stage()
                    except Exception:
                        stage = "dating"
                    flags_fn = getattr(agent, "is_special_voice_moment", None)
                    flags = flags_fn(now=now) if callable(flags_fn) else {}
                    user_distress = bool(flags.get("user_high_distress", False)) or (
                        bool(sentiment_ctx) and sentiment_ctx.get("sentiment") == "negative"
                    )
                    dec = _tts.evaluate_voice_surprise(
                        text,
                        session_id=session_id,
                        hour=now.hour,
                        user_high_distress=user_distress,
                        is_birthday=bool(flags.get("is_birthday", False)),
                        is_anniversary=bool(flags.get("is_anniversary", False)),
                        stage=stage,
                    )
                    if dec.get("send_voice") and dec.get("speech_text"):
                        clip = await _tts.synthesize_async(str(dec["speech_text"]))
                        if clip is not None:
                            sent = await self._deliver_voice(channel, chat_id, clip)
                            if sent:
                                _tts.VoiceSurpriseLedger().record_sent(
                                    session_id, reason=str(dec.get("reason") or ""),
                                )
                except Exception:
                    sent = False

            if not sent:
                if channel == "line":
                    text = self._prepare_line_proactive_text(chat_id, text, agent=agent)
                sent = await self._deliver_text(channel, chat_id, text)
                if sent and channel == "line":
                    self._record_line_proactive_cadence(chat_id, text)
            if not sent:
                logger.warning("[Proactive:%s] Delivery skipped or rejected for %s", channel, chat_id)
                return False
            count = self._increment_count(channel)
            _pstate.record_sent(session_id, now=now)
            logger.info(
                "[Proactive:%s] Delivered message #%d to %s.",
                channel, count, chat_id,
            )
        except Exception as exc:
            logger.error("[Proactive:%s] Delivery failed: %s", channel, exc)
            return False

        # Optionally attach a selfie — gated by config probability and Seedream key.
        if candidate is None or candidate.source != "photo_throwback":
            await self._maybe_send_selfie(chat_id, channel=channel, now=b_now, user_now=now)
        return True

    async def _maybe_send_wish(
        self, chat_id: int | str, now: datetime, *, channel: str = "telegram",
    ) -> bool:
        """If a pending wish scores high enough, surface it through Unified Hard Gates."""
        if not config.proactive_channel_allowed(channel):
            return False
        if not self._can_deliver(channel):
            return False
        try:
            from .wishlist import WishlistManager
        except ImportError:
            return False

        user_now, bot_now = timectx.resolve_user_and_bot_now(now)
        wl = WishlistManager()
        due = wl.due_now(bot_now)
        if not due:
            return False
        wish, score = due[0]

        session_id = self._chat_session_id(chat_id, channel=channel)
        agent = self._sm.get_or_create(session_id)

        avail = "free"
        try:
            from ..core import life_sim as _life_sim
            avail = str(_life_sim.get_current_activity(bot_now).get("availability") or "free")
        except Exception:
            avail = "free"

        stage = "getting_close"
        try:
            stage = agent.memory.relationship.get_stage()
        except Exception:
            stage = "getting_close"

        focus_quiet = False
        try:
            from ..core.co_experience import CoExperienceStore
            focus_quiet = CoExperienceStore().is_quiet_focus_active(session_id, now=bot_now)
        except Exception:
            focus_quiet = False

        cand = ProactiveCandidate(
            id=f"wish:{wish.id}",
            source="wishlist",
            topic=wish.text[:80],
            prompt_hint=wish.text,
            priority=75,
            urgency=min(1.0, float(score)),
            allow_when_busy=False,
            metadata={"wish_id": wish.id, "wish_text": wish.text},
        )
        allowed, reason = evaluate_hard_gates(
            cand,
            session_id=session_id,
            now=user_now,
            quiet_range=self._quiet_range(),
            max_daily=self._max_daily(),
            stage=stage,
            companion_availability=avail,
            can_deliver=True,
            enabled=config.get_bool("proactive", "enabled", default=True),
            presence=_pstate.get_presence_store(),
            channel_today_count=self._channel_count(channel),
            focus_quiet_active=focus_quiet,
        )
        if not allowed:
            logger.debug("[Proactive:%s] Hard gate blocked wish %s (%s)", channel, wish.id, reason)
            return False

        logger.info("[Proactive:%s] Wish '%s' due (score=%.3f)", channel, wish.text[:40], score)

        prompt = _build_wish_prompt(wish.text, user_now)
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
            if channel == "line":
                text = self._prepare_line_proactive_text(chat_id, text, agent=agent)
            sent = await self._deliver_text(channel, chat_id, text)
            if not sent:
                return False
            if channel == "line":
                self._record_line_proactive_cadence(chat_id, text)
            count = self._increment_count(channel)
            _pstate.record_sent(session_id, now=user_now)
            wl.mark_surfaced(wish.id)
            logger.info(
                "[Proactive:%s] Surfaced wish #%d to %s (id=%s)",
                channel, count, chat_id, wish.id,
            )
            return True
        except Exception as exc:
            logger.error("[Proactive:%s] Wish delivery failed: %s", channel, exc)
            return False

    async def _maybe_send_selfie(
        self,
        chat_id: int | str,
        *,
        channel: str = "telegram",
        now: datetime | None = None,
        user_now: datetime | None = None,
    ) -> None:
        """Roll the dice on attaching a selfie after a proactive message."""
        if not self._can_deliver(channel):
            return
        if user_now is not None and now is not None:
            u_now, b_now = user_now, now
        else:
            u_now, b_now = timectx.resolve_user_and_bot_now(now)
        if self._in_quiet_hours(u_now.hour):
            return
        try:
            from ..core import life_sim as _life_sim
            avail = str(_life_sim.get_current_activity(b_now).get("availability") or "free").lower()
            if avail in ("sleeping", "busy", "commuting"):
                return
        except Exception:
            pass
        try:
            from ..core.co_experience import CoExperienceStore
            sid = self._chat_session_id(chat_id, channel=channel)
            if CoExperienceStore().is_quiet_focus_active(sid, now=b_now):
                return
        except Exception:
            pass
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
            result = await loop.run_in_executor(None, lambda: take_selfie(now=b_now))
            if channel == "line":
                if self._line_bot is not None:
                    cap = result.caption() or ""
                    await self._line_bot.send_photo(str(chat_id), result.path, caption=cap)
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
        if self._today == timectx.now_in_user_tz().date():
            counts = dict(self._today_counts)
            tg_count = self._channel_count("telegram")
            if tg_count > 0:
                counts["telegram"] = tg_count
        return {
            "enabled": config.get_bool("proactive", "enabled", default=True),
            "primaryChannel": config.proactive_primary_channel(),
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
      2. channels.telegram.chatId (auto-captured on first inbound Telegram message)
      3. First entry in channels.telegram.allowedUsers
    """
    raw_explicit = config.get("proactive", "chatId", default=None)
    if raw_explicit not in (None, ""):
        try:
            explicit = int(raw_explicit)
            if explicit:
                return explicit
        except (TypeError, ValueError):
            pass

    raw_learned = config.get("channels", "telegram", "chatId", default=None)
    if raw_learned not in (None, ""):
        try:
            learned = int(raw_learned)
            if learned:
                return learned
        except (TypeError, ValueError):
            pass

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
