"""
Daily planner for HerAndHim.

Generates a realistic 24-hour schedule once per day based on:
  - Soul & Persona (character traits, speaking style)
  - Profile (location, job, daily habits, hobbies)
  - Weather (fetched from Open-Meteo for the character's city)
  - Date context (weekday/weekend, season)
  - Random mood/energy variation

The plan is saved to ``context/calendar/today_plan.md`` and loaded into the
agent's system prompt via ``calendar_instruction``, so it naturally influences
conversations throughout the day.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .. import config
from ..core import timectx
from ..core.llm.base import LLMProvider

logger = logging.getLogger(__name__)

# ── Random daily mood pool ───────────────────────────────────────────────────

_MOODS = [
    "今天精力充沛，心情很好，想搞点事情",
    "今天状态一般般，有点懒散，想躺平",
    "今天状态在线，特别想专心做点事",
    "今天有点累，想多休息，慢慢来",
    "今天心情特别好，想出门逛逛走走",
    "今天有点小焦虑，手头有个 deadline 在催",
    "今天很放松，没什么压力，随心所欲",
    "今天有点想家，想给爸妈打个电话",
    "今天很有干劲，想把拖延的事情做完",
    "今天有点丧，需要奶茶续命",
    "今天莫名开心，想给男朋友分享一堆东西",
    "今天有点感冒的迹象，嗓子不太舒服",
]

_MOODS_EN = [
    "feeling energized today, good mood, want to make things happen",
    "kind of meh today, a bit lazy, want to take it slow",
    "in the zone today, really want to focus and get things done",
    "a little tired today, want more rest, no rushing",
    "in a great mood today, want to get out and wander",
    "slightly anxious today — there's a deadline hanging over me",
    "very relaxed today, no pressure, just going with the flow",
    "a bit homesick today, want to call my parents",
    "motivated today, want to finally clear the stuff I've been putting off",
    "a little down today, need a coffee to keep going",
    "inexplicably happy today, want to share a bunch of things with them",
    "feeling a cold coming on today, throat's a bit scratchy",
]

_MOODS_TH = [
    "วันนี้รู้สึกสดชื่น มีพลัง อยากทำอะไรสนุกๆ หรือจัดการงานให้เสร็จไวๆ",
    "วันนี้แอบขี้เกียจนิดหน่อย อยากเนือยๆ พักผ่อนตามใจตัวเอง",
    "วันนี้โฟกัสงานได้ดีมาก อยากลุยเคลียร์สิ่งที่ค้างไว้",
    "วันนี้แอบเหนื่อยๆ เพลียๆ อยากค่อยเป็นค่อยไป ไม่รีบร้อน",
    "วันนี้อารมณ์ดีเป็นพิเศษ อยากออกไปเดินเล่นหรือแวะคาเฟ่",
    "วันนี้แอบกังวลนิดนึง เพราะมีเดดไลน์ใกล้เข้ามา",
    "วันนี้รู้สึกชิลมาก ไม่กดดัน ปล่อยไหลไปเรื่อยๆ",
    "วันนี้นึกถึงที่บ้านขึ้นมาหน่อยๆ อยากโทรคุยกับแม่",
    "วันนี้ฮึดมาก อยากสะสางงานที่ดองไว้ให้จบ",
    "วันนี้แอบหน่วงนิดหน่อย ต้องพึ่งชาเย็น/กาแฟช่วยฮีล",
    "วันนี้อยู่ดีๆ ก็อารมณ์ดี อยากเล่าเรื่องโน้นเรื่องนี้ให้อีกฝ่ายฟังเยอะๆ",
    "วันนี้รู้สึกเหมือนจะเป็นหวัดนิดๆ เจ็บคอนิดหน่อย",
    "วันนี้ฝนตกปรอยๆ เลยอยากขดตัวอยู่บ้านฟังเพลงเบาๆ",
]

_WEEKDAYS_ZH = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_WEEKDAYS_TH = ["วันจันทร์", "วันอังคาร", "วันพุธ", "วันพฤหัสบดี", "วันศุกร์", "วันเสาร์", "วันอาทิตย์"]

# ── Holiday / special day calendar ───────────────────────────────────────────

# Fixed-date holidays & special days
_FIXED_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 1):   "元旦🎉",
    (2, 14):  "情人节💕",
    (3, 8):   "妇女节/女生节",
    (3, 12):  "植树节",
    (3, 14):  "白色情人节",
    (4, 1):   "愚人节",
    (5, 1):   "劳动节🎉",
    (5, 4):   "青年节",
    (5, 20):  "520表白日💕",
    (6, 1):   "儿童节",
    (6, 18):  "618购物节🛒",
    (7, 7):   "七夕情人节💕",
    (8, 1):   "建军节",
    (9, 10):  "教师节",
    (10, 1):  "国庆节🇨🇳",
    (10, 2):  "国庆假期",
    (10, 3):  "国庆假期",
    (10, 4):  "国庆假期",
    (10, 5):  "国庆假期",
    (10, 6):  "国庆假期",
    (10, 7):  "国庆假期",
    (10, 31): "万圣节🎃",
    (11, 11): "双十一/光棍节🛒",
    (12, 24): "平安夜🎄",
    (12, 25): "圣诞节🎄",
    (12, 31): "跨年夜🎆",
}

# Lunar-calendar holidays — approximate dates, update yearly.
# Keyed by year -> list of (month, day, name).
_LUNAR_HOLIDAYS: dict[int, list[tuple[int, int, str]]] = {
    2025: [
        (1, 28, "除夕"), (1, 29, "春节🧧"), (1, 30, "春节假期"), (1, 31, "春节假期"),
        (2, 1, "春节假期"), (2, 2, "春节假期"), (2, 3, "春节假期"), (2, 4, "春节假期"),
        (2, 12, "元宵节🏮"),
        (4, 4, "清明节"),
        (5, 31, "端午节"),
        (10, 6, "中秋节🥮"),
    ],
    2026: [
        (2, 16, "除夕"), (2, 17, "春节🧧"), (2, 18, "春节假期"), (2, 19, "春节假期"),
        (2, 20, "春节假期"), (2, 21, "春节假期"), (2, 22, "春节假期"),
        (3, 3, "元宵节🏮"),
        (4, 5, "清明节"),
        (6, 19, "端午节"),
        (9, 25, "中秋节🥮"),
    ],
    2027: [
        (2, 5, "除夕"), (2, 6, "春节🧧"), (2, 7, "春节假期"), (2, 8, "春节假期"),
        (2, 9, "春节假期"), (2, 10, "春节假期"), (2, 11, "春节假期"),
        (2, 20, "元宵节🏮"),
        (4, 5, "清明节"),
        (6, 9, "端午节"),
        (9, 15, "中秋节🥮"),
    ],
}


def _get_holiday_info(now: datetime) -> str:
    """Return a description of today's holiday status and upcoming events.

    Looks the persona's home country up in the cultural-calendar store
    (see ``herandhim.core.culture``).  Falls back to
    the legacy CN ``_FIXED_HOLIDAYS`` / ``_LUNAR_HOLIDAYS`` tables when
    no country is configured or no calendar exists for it — preserves
    behaviour for original CN single-tenant installs.
    """
    from ..core import culture

    today_date = now.date()
    country = (
        config.get_str("companion", "companionCountry", default="")
        or config.get_str("user", "userCountry", default="")
        or ""
    )

    cal_entry: dict | None = None
    upcoming_items: list[dict] = []
    country_known = bool(country and country != "OTHER")
    if country_known:
        cal_entry = culture.get_holiday_for_date(country, today_date)
        upcoming_items = culture.get_upcoming(country, within_days=4,
                                              from_date=today_date)

    # Once we know the persona's country, always emit the English-style
    # block — falling back to the legacy CN string when there happens
    # to be no holiday in window would inject Chinese text into an
    # English persona's system prompt.
    if country_known or cal_entry is not None or upcoming_items:
        parts: list[str] = []
        if cal_entry is not None:
            emoji = cal_entry.get("emoji") or "🎉"
            name = cal_entry.get("name") or "today's holiday"
            sig = cal_entry.get("significance") or ""
            parts.append(f"{emoji} Today is {name}." + (f" {sig}" if sig else ""))
        else:
            is_weekend = now.weekday() >= 5
            parts.append("Weekend rest day." if is_weekend else "Regular weekday.")
        # Strip today out of upcoming and keep next 1-3
        future = [u for u in upcoming_items if u.get("date") != today_date.isoformat()]
        if future:
            pieces = []
            for u in future[:3]:
                try:
                    d = datetime.strptime(u["date"], "%Y-%m-%d").date()
                    days = (d - today_date).days
                except (KeyError, ValueError):
                    continue
                pieces.append(
                    f"{u.get('emoji','📅')} {u.get('name','event')} in {days} day"
                    + ("s" if days != 1 else "")
                )
            if pieces:
                parts.append(" (" + "; ".join(pieces) + ")")
        return "".join(parts)

    # ── Legacy CN fallback ────────────────────────────────────────────
    today_key = (now.month, now.day)
    year = now.year

    holiday = _FIXED_HOLIDAYS.get(today_key)
    if not holiday:
        for m, d, name in _LUNAR_HOLIDAYS.get(year, []):
            if m == now.month and d == now.day:
                holiday = name
                break

    upcoming: list[str] = []
    for delta in range(1, 4):
        future_dt = now + timedelta(days=delta)
        fkey = (future_dt.month, future_dt.day)
        h = _FIXED_HOLIDAYS.get(fkey)
        if not h:
            for m, d, name in _LUNAR_HOLIDAYS.get(year, []):
                if m == future_dt.month and d == future_dt.day:
                    h = name
                    break
        if h:
            upcoming.append(f"{delta}天后是{h}")

    parts = []
    if holiday:
        parts.append(f"🎉 今天是{holiday}！放假/特殊日子")
    else:
        is_weekend = now.weekday() >= 5
        parts.append("周末休息日" if is_weekend else "普通工作日")
    if upcoming:
        parts.append("（" + "；".join(upcoming) + "）")
    return "".join(parts)

# ── Shanghai default coords (from PROFILE.md) ───────────────────────────────

_DEFAULT_LAT, _DEFAULT_LON = 31.2304, 121.4737

_WMO_ZH = {
    0: "晴天", 1: "大部晴", 2: "多云", 3: "阴天",
    45: "雾", 48: "霜雾",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪",
    77: "雪粒", 80: "阵雨", 81: "中阵雨", 82: "大阵雨",
    85: "小雪阵", 86: "大雪阵",
    95: "雷暴", 96: "雷暴+小冰雹", 99: "雷暴+大冰雹",
}


def _fetch_weather_brief(
    lat: float = _DEFAULT_LAT,
    lon: float = _DEFAULT_LON,
    city: str = "Shanghai",
) -> str:
    """Fetch today's weather summary. Tries multiple providers, then falls back.

    Providers in order:
      1. Open-Meteo (free, no key) — often blocked from Fly Singapore region
      2. wttr.in (free, no key, mirrors many sources) — reliable fallback
      3. Seasonal fallback (no network) — last resort
    """
    fetched = _try_open_meteo(lat, lon) or _try_wttr_in(city)
    if fetched:
        return fetched
    logger.info("[Planner] All weather providers failed — using seasonal fallback")
    return _seasonal_fallback_weather()


def _try_open_meteo(lat: float, lon: float) -> str | None:
    """Return formatted weather, or None on failure."""
    try:
        params = urllib.parse.urlencode({
            "latitude": lat,
            "longitude": lon,
            "daily": "temperature_2m_max,temperature_2m_min,weather_code,precipitation_sum",
            "current": "temperature_2m,weather_code",
            "forecast_days": 1,
            "timezone": "auto",
        })
        url = f"https://api.open-meteo.com/v1/forecast?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": "HerAndHim/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        logger.debug("[Planner] Open-Meteo unavailable: %s", exc)
        return None

    current = data.get("current", {})
    daily = data.get("daily", {})
    temp_now = current.get("temperature_2m", "?")
    code_now = current.get("weather_code", 0)
    hi = daily.get("temperature_2m_max", [None])[0]
    lo = daily.get("temperature_2m_min", [None])[0]
    precip = daily.get("precipitation_sum", [0])[0]
    condition = _WMO_ZH.get(code_now, f"天气代码{code_now}")

    parts = [f"当前天气：{condition}，{temp_now}°C"]
    if hi is not None and lo is not None:
        parts.append(f"今日气温：{lo}°C ~ {hi}°C")
    if precip and precip > 0:
        parts.append(f"降水量：{precip}mm")
    return "\n".join(parts)


def _try_wttr_in(city: str) -> str | None:
    """wttr.in mirrors several weather sources and is generally reachable
    from regions where Open-Meteo's edge gets 502/504. JSON via ``?format=j1``.
    """
    # wttr.in can be slow (it fans out to several upstream weather APIs);
    # give it more time than the typical free API.
    try:
        url = f"https://wttr.in/{urllib.parse.quote(city)}?format=j1&lang=zh"
        req = urllib.request.Request(url, headers={
            "User-Agent": "curl/7.88.1",  # wttr.in tunes its response for curl UA
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        logger.debug("[Planner] wttr.in unavailable: %s", exc)
        return None

    current = (data.get("current_condition") or [{}])[0]
    today = (data.get("weather") or [{}])[0]

    temp_now = current.get("temp_C", "?")
    desc_zh = ""
    for d in current.get("lang_zh") or []:
        if d.get("value"):
            desc_zh = d["value"]
            break
    if not desc_zh:
        desc_zh = (current.get("weatherDesc") or [{}])[0].get("value", "")
    humidity = current.get("humidity")
    precip_mm = current.get("precipMM")
    hi = today.get("maxtempC")
    lo = today.get("mintempC")

    parts = [f"当前天气：{desc_zh or '未知'}，{temp_now}°C"]
    if hi and lo:
        parts.append(f"今日气温：{lo}°C ~ {hi}°C")
    if humidity:
        parts.append(f"湿度：{humidity}%")
    if precip_mm and float(precip_mm) > 0:
        parts.append(f"降水量：{precip_mm}mm")
    return "\n".join(parts)


def _seasonal_fallback_weather() -> str:
    """Best-effort Shanghai-style weather when Open-Meteo is unreachable.

    The downstream prompt prefers having ANY signal over a blank line, so we
    pick a plausible string from the month + a tiny bit of jitter. Better than
    leaving the LLM to invent August snow.
    """
    import random as _r
    m = timectx.now_in_bot_tz().month
    bands = {
        1:  [("阴冷干燥", 3, 8), ("小雨偏冷", 4, 9)],
        2:  [("阴天偏冷", 5, 11), ("小雨初春", 7, 13)],
        3:  [("多云转晴", 10, 16), ("阴有阵雨", 9, 14)],
        4:  [("多云回暖", 14, 22), ("阴有小雨", 12, 18)],
        5:  [("多云偏热", 19, 27), ("阴有阵雨", 17, 23)],
        6:  [("梅雨潮湿", 22, 28), ("多云闷热", 24, 30)],
        7:  [("晴热高温", 28, 34), ("午后雷阵雨", 26, 32)],
        8:  [("晴热高温", 27, 33), ("午后雷阵雨", 26, 31)],
        9:  [("多云转晴", 22, 28), ("阵雨转凉", 20, 25)],
        10: [("秋高气爽", 16, 23), ("阴天转凉", 14, 19)],
        11: [("阴冷多云", 10, 16), ("小雨偏凉", 8, 13)],
        12: [("阴冷干燥", 4, 10), ("阵雨偏冷", 5, 11)],
    }
    cond, lo, hi = _r.choice(bands.get(m, [("天气一般", 15, 22)]))
    return (
        f"当前天气：{cond}（实时数据暂不可用，按季节估）\n"
        f"今日气温：{lo}°C ~ {hi}°C"
    )


# ── File helpers ─────────────────────────────────────────────────────────────

def _load_text(path: str) -> str:
    """Load text from a file or all files in a directory."""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    if os.path.isdir(path):
        parts = []
        for fname in sorted(os.listdir(path)):
            fpath = os.path.join(path, fname)
            if os.path.isfile(fpath):
                with open(fpath, "r", encoding="utf-8") as f:
                    parts.append(f.read().strip())
        return "\n\n".join(parts)
    return ""


def _gather_realtime_signals(city: str = "Shanghai", weekday_zh: str = "") -> str:
    """Pull a small grounded brief about today: local events + headlines.

    Uses Tavily web search if configured; returns empty string otherwise so
    the planner stays honest (no inventing concert names when nothing was
    actually fetched). The planner prompt below leans on this — when the
    block is empty, it falls back to vague, season-typical activities.
    """
    try:
        from ..core.tools import web_search
        # Probe whether Tavily is configured for this tenant.
        if not config.get_str("tavily", "apiKey", env="TAVILY_API_KEY"):
            return ""
    except Exception:
        return ""

    today_str = timectx.now_in_bot_tz().strftime("%Y-%m-%d")
    queries = [
        f"{city} 今日活动 演出 展览 {today_str}",
        f"{city} 本周 活动 演唱会 市集 美食节",
    ]

    parts: list[str] = []
    for q in queries:
        try:
            result = web_search(
                query=q,
                search_depth="basic",
                topic="general",
                max_results=4,
                time_range="week",
            )
        except Exception as exc:
            logger.debug("[Planner] web_search failed (%s): %s", q, exc)
            continue
        if not result or result.startswith("Error"):
            continue
        # Trim each search payload — we want grounding, not transcript dumps.
        snippet = result.strip()
        if len(snippet) > 1500:
            snippet = snippet[:1500] + "\n…(truncated)"
        parts.append(f"### 查询「{q}」\n{snippet}")
    return "\n\n".join(parts)


def _plan_path() -> str:
    return os.path.join(str(config.HERANDHIM_HOME), "context", "calendar", "today_plan.md")


def _plan_json_path() -> str:
    return os.path.join(str(config.HERANDHIM_HOME), "context", "calendar", "today_plan.json")


_PRE_DATING_FORBIDDEN_TERMS: tuple[str, ...] = (
    "แฟน",
    "ที่รัก",
    "boyfriend",
    "girlfriend",
    "my partner",
    "男朋友",
    "女朋友",
    "恋人",
)


def _get_relationship_stage() -> tuple[str, bool]:
    """Return ``(stage, dating_confirmed)`` from RelationshipStore with config fallback."""
    try:
        from ..core.memory.emotional_graph import RelationshipStore

        prog = RelationshipStore().get_progression_state()
        stage = str(prog.get("stage") or "just_met")
        return stage, bool(prog.get("dating_confirmed"))
    except Exception:
        mode = config.relationship_start_mode()
        return mode, mode == "dating"


def _plan_violates_pre_dating(slots: list[dict[str, Any]]) -> bool:
    """Return True if any slot assumes an official romantic partner relationship."""
    for item in slots:
        if not isinstance(item, dict):
            continue
        act = str(item.get("activity") or item.get("desc") or "").lower()
        if any(term in act for term in _PRE_DATING_FORBIDDEN_TERMS):
            return True
    return False


def _build_relationship_stage_rule(stage: str, lang_code: str) -> str:
    """Return explicit relationship-stage constraints for daily schedule generation."""
    if stage == "just_met":
        if lang_code == "zh":
            return (
                "## 当前关系阶段约束（极其重要）\n"
                "- 你们现在只是「刚认识」的状态，**还不是男女朋友/恋人**。\n"
                "- 规划自己的独立日常生活，**严禁**在任何时间段出现“男朋友”“女朋友”“恋人”“向对象撒娇”“粘着对象”等情侣前提的描述。"
            )
        if lang_code == "th":
            return (
                "## สถานะความสัมพันธ์ตอนนี้ (สำคัญมาก!!)\n"
                "- ตอนนี้เธอและอีกฝ่าย **เพิ่งรู้จักกัน (ยังไม่ได้เป็นแฟนกัน)**\n"
                "- วางแผนชีวิตประจำวันของตัวเธอเองแบบเป็นอิสระ **ห้าม**เขียนคำว่า \"แฟน\", \"คุณแฟน\", \"ที่รัก\", \"อ้อนแฟน\" หรือสมมติว่าคบเป็นแฟนกันแล้วในช่องกิจกรรมเด็ดขาด"
            )
        return (
            "## Current Relationship Stage Constraint (CRITICAL)\n"
            "- Right now you and the user have **JUST MET (NOT dating yet)**.\n"
            "- Plan your own independent daily life; **DO NOT** include \"boyfriend\", \"girlfriend\", \"partner\", \"lover\", or clingy/romantic partner activities in any slot."
        )

    if stage == "getting_close":
        if lang_code == "zh":
            return (
                "## 当前关系阶段约束（极其重要）\n"
                "- 你们现在处于「互相了解/暧昧期」，**还没有正式确定男女朋友关系**。\n"
                "- 以自己的生活日常为主，**不要**在日程里把对方称为“男朋友”“女朋友”或“对象”。"
            )
        if lang_code == "th":
            return (
                "## สถานะความสัมพันธ์ตอนนี้ (สำคัญมาก!!)\n"
                "- ตอนนี้อยู่ในช่วง **กำลังทำความรู้จัก / คนคุย (ยังไม่ได้ตกลงเป็นแฟนกัน)**\n"
                "- โฟกัสกับชีวิตประจำวันของตัวเธอเอง **ห้าม**เรียกอีกฝ่ายว่า \"แฟน\" / \"คุณแฟน\" หรือเขียนว่า \"อ้อนแฟน\" ในตารางกิจกรรม"
            )
        return (
            "## Current Relationship Stage Constraint (CRITICAL)\n"
            "- Right now you are **GETTING CLOSE (NOT officially dating yet)**.\n"
            "- Focus on your own daily routine; **DO NOT** refer to them as \"boyfriend\", \"girlfriend\", or \"partner\" in schedule slots."
        )

    if lang_code == "zh":
        return (
            "## 当前关系阶段\n"
            "- 你们已经是恋人关系，可以偶尔穿插自然想念或发消息的日常，但仍要保留完整的个人生活安排。"
        )
    if lang_code == "th":
        return (
            "## สถานะความสัมพันธ์ตอนนี้\n"
            "- ตอนนี้เป็นแฟนกันแล้ว สามารถแทรกโมเมนต์คิดถึงหรือทักแชทหาแฟนตามธรรมชาติได้บ้าง โดยยังคงตารางชีวิตของตัวเองให้ครบถ้วน"
        )
    return (
        "## Current Relationship Stage\n"
        "- You are officially dating; occasional natural texting or thinking-of-them moments are fine alongside a full personal day."
    )


def plan_is_stale() -> bool:
    """Return True if today's plan (json or md) is missing, corrupt, or from a past day.

    Compares in the persona's timezone so the day boundary matches when the
    plan is regenerated (00:0x bot-tz), not the container's UTC midnight."""
    from datetime import timezone

    from ..core import life_sim as _life_sim

    bot_now = timectx.now_in_bot_tz()
    jp = _plan_json_path()
    if os.path.exists(jp):
        mtime = datetime.fromtimestamp(os.path.getmtime(jp), tz=timezone.utc)
        if mtime.astimezone(bot_now.tzinfo).date() == bot_now.date():
            try:
                raw = json.loads(open(jp, "r", encoding="utf-8").read())
                if isinstance(raw, dict) and isinstance(raw.get("slots"), list) and len(raw["slots"]) > 0:
                    _, dating_confirmed = _get_relationship_stage()
                    if not dating_confirmed and _plan_violates_pre_dating(raw["slots"]):
                        return True
                    return False
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    mp = _plan_path()
    if os.path.exists(mp):
        mtime = datetime.fromtimestamp(os.path.getmtime(mp), tz=timezone.utc)
        if mtime.astimezone(bot_now.tzinfo).date() == bot_now.date():
            try:
                with open(mp, "r", encoding="utf-8") as fh:
                    if _life_sim._parse_markdown_slots(fh.read()):  # noqa: SLF001
                        return False
            except OSError:
                pass
    return True


async def ensure_fresh_plan(provider: LLMProvider) -> bool:
    """Self-heal: regenerate today's plan if it's missing or stale.

    Cheap no-op once the plan is fresh (just a date check).  Lets the plan
    recover mid-day when the 00:01 planner tick was missed (e.g. the worker was
    suspended at the time), instead of leaving the user with no schedule — and
    no weather/activity for the daily outfit — until tomorrow.
    """
    try:
        if plan_is_stale():
            logger.info("[Planner] plan missing/stale — regenerating on demand")
            await generate_daily_plan(provider)
            return True
    except Exception as exc:
        logger.warning("[Planner] ensure_fresh_plan failed: %s", exc)
    return False


def _season(month: int) -> str:
    if month in (3, 4, 5):
        return "春天"
    if month in (6, 7, 8):
        return "夏天"
    if month in (9, 10, 11):
        return "秋天"
    return "冬天"


def _season_en(month: int) -> str:
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "autumn"
    return "winter"


def _season_th(month: int) -> str:
    if month in (3, 4, 5):
        return "ฤดูร้อน"
    if month in (6, 7, 8, 9, 10):
        return "ฤดูฝน"
    return "ฤดูหนาว"


# ── Core generation ──────────────────────────────────────────────────────────

def _recent_affect_events(days: int = 1) -> list[dict]:
    """Read the tenant's emotional-graph events from the last N days.

    The live affect data sits under the per-group dir
    (context/groups/<sid>/affect/emotional_graph.jsonl); fall back to the
    non-group path for single-tenant installs. Best-effort: [] on anything.
    """
    import glob as _glob
    home = str(config.HERANDHIM_HOME)
    paths = _glob.glob(os.path.join(
        home, "context", "groups", "*", "affect", "emotional_graph.jsonl"))
    paths.append(os.path.join(home, "context", "affect", "emotional_graph.jsonl"))
    cutoff = (timectx.now_in_bot_tz().replace(tzinfo=None) - timedelta(days=days)).isoformat(timespec="seconds")
    events: list[dict] = []
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if e.get("ts", "") >= cutoff:
                        events.append(e)
        except OSError:
            continue
    return events


def _yesterday_mood_bias(is_zh: bool, *, is_th: bool = False) -> str:
    """A clause appended to today's random mood so yesterday's real emotional
    residue carries over — nobody wakes up factory-reset after a rough day."""
    events = _recent_affect_events(days=1)
    if len(events) < 2:
        return ""
    score = 0.0
    for e in events:
        w = float(e.get("intensity", 0) or 0)
        if e.get("sentiment") == "negative":
            score -= w
        elif e.get("sentiment") == "positive":
            score += w
    if score <= -1.0:
        if is_zh:
            return "（昨天心情有点低落，今天醒来还带着一点余绪，白天慢慢缓过来）"
        if is_th:
            return " (เมื่อวานแอบนอยด์/เหนื่อยนิดหน่อย วันนี้ตื่นมายังมีอารมณ์ค้างอยู่นิดนึง แล้วค่อยๆ ดีขึ้นระหว่างวัน)"
        return (" (yesterday left you a bit low — today starts slightly subdued "
                "and gradually lifts through the day)")
    if score >= 1.5:
        if is_zh:
            return "（昨天过得很开心，今天还带着那股好心情的余温）"
        if is_th:
            return " (เมื่อวานแฮปปี้มาก วันนี้เลยยังติดอารมณ์ดีจากเมื่อวานมาอยู่)"
        return " (yesterday was genuinely good — today still carries that lift)"
    return ""


def _maybe_distill_relationship(provider: LLMProvider, now: datetime,
                                is_zh: bool) -> None:
    """Monthly 'how we've grown' distillation → context/persona/evolution.md.

    The persona dir is loaded whole into the system prompt, so this file makes
    month-3 actually FEEL different from day-1: the nicknames that stuck, the
    running jokes, the rituals, what she's learned about how to talk to them.
    Runs on the 1st of the month (or once bootstrap if missing and there's
    enough history). Best-effort; never blocks the plan.
    """
    evo_path = os.path.join(str(config.HERANDHIM_HOME), "context", "persona",
                            "evolution.md")
    if now.day != 1 and os.path.isfile(evo_path):
        return
    # Need some history to distill — use the memory file as the source.
    import glob as _glob
    mem_paths = _glob.glob(os.path.join(
        str(config.HERANDHIM_HOME), "context", "groups", "*", "memory", "MEMORY.md"))
    mem = ""
    for p in mem_paths:
        try:
            with open(p, "r", encoding="utf-8") as f:
                mem = f.read().strip()
            break
        except OSError:
            continue
    if len(mem) < 400:        # not enough shared history yet
        return
    recent = _recent_affect_events(days=30)
    tone = ""
    if recent:
        pos = sum(1 for e in recent if e.get("sentiment") == "positive")
        neg = sum(1 for e in recent if e.get("sentiment") == "negative")
        tone = f"(last 30 days: {pos} warm moments, {neg} rough ones)"
    from ..core import lang as _lang
    _, dating_confirmed = _get_relationship_stage()
    distill_subject = (
        "distilling a couple's relationship"
        if dating_confirmed
        else "distilling the growing connection between two people getting to know each other (not officially dating yet)"
    )
    lang_name = "中文" if is_zh else ("ภาษาไทย (Thai)" if _lang.is_thai() else "English")
    prompt = (
        f"You are {distill_subject} from the companion's own "
        f"memory notes. Write in {lang_name}, in second person addressed to HER "
        f"(the companion), max 180 words, as a markdown section titled "
        f"'## Us — how we've grown'. Cover ONLY what's actually evidenced in "
        f"the notes: pet names that stuck, running jokes, little rituals, what "
        f"you've learned about how they like to be talked to, how your own way "
        f"of talking to them has changed. No dates, no lists of facts, no "
        f"invented events. {tone}\n\n--- MEMORY NOTES ---\n{mem[:3000]}"
    )
    try:
        r = provider.chat(messages=[{"role": "user", "content": prompt}],
                          tools=[], temperature=0.5, max_tokens=400, timeout=60)
        body = (r.choices[0].message.content or "").strip()
        if len(body) < 60:
            return
        from pathlib import Path

        from ..core.life_sim import _atomic_write_text
        _atomic_write_text(
            Path(evo_path),
            "<!-- auto-distilled monthly from memory; do not hand-edit -->\n" + body + "\n",
        )
        logger.info("[Planner] relationship evolution distilled (%d chars)", len(body))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Planner] evolution distillation skipped: %s", exc)


async def generate_daily_plan(provider: LLMProvider) -> None:
    """Generate the structured daily plan and save both ``today_plan.json`` and ``today_plan.md``.

    Supports Chinese (``zh``), Thai (``th``), and English (``en``), incorporating
    persistent side-cast characters/places and multi-day personal mini-arcs.
    """
    from ..core import lang as _lang
    from ..core import life_sim as _life_sim
    from ..core.life_world import MiniArcStore, SideCastStore

    is_zh = _lang.is_chinese()
    is_th = _lang.is_thai()
    lang_code = "zh" if is_zh else ("th" if is_th else "en")
    logger.info("[Planner] Starting daily schedule generation (lang=%s)...", lang_code)

    home = str(config.HERANDHIM_HOME)
    context_dir = os.path.join(home, "context")
    pkg_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # Load identity layers (user-customised, then fall back to templates)
    profile = _load_text(os.path.join(context_dir, "profile"))
    if not profile:
        profile = _load_text(os.path.join(pkg_dir, "templates", "profile", "PROFILE.md"))

    persona = _load_text(os.path.join(context_dir, "persona"))
    if not persona:
        persona = _load_text(os.path.join(pkg_dir, "templates", "persona", "girlfriend.md"))

    soul = _load_text(os.path.join(context_dir, "soul"))
    if lang_code.startswith("th"):
        from ..core.thai_style import is_legacy_chinese_soul, load_thai_soul_template

        if not soul or is_legacy_chinese_soul(soul):
            soul = load_thai_soul_template() or soul
    if not soul:
        soul = _load_text(os.path.join(pkg_dir, "templates", "soul", "SOUL.md"))

    # Real-time signals (weather + local events) — both run off the executor
    # so the planner doesn't block on slow weather/search providers.
    # Resolve the persona's real city → coordinates so the daily plan's
    # weather reflects where she actually lives, not a hardcoded Shanghai.
    # Falls back to the Shanghai default inside _fetch_weather_brief when
    # the city isn't in the seeded store.
    from ..core import city as _city
    _country = (config.get_str("companion", "companionCountry", default="")
                or config.get_str("user", "userCountry", default="") or "")
    _region = config.get_str("companion", "companionRegion", default="") or ""
    _cprof = _city.get_city(_country, _region) if _country else None

    # Ground the day in a rich sense of the city she lives in — its food,
    # transit, seasons, religion, places locals go — so the schedule reads like
    # a real local's, not a generic one. Falls back to the short vibe blurb.
    if _cprof:
        _city_ctx = _cprof.get("profile") or _cprof.get("vibe") or ""
        if _city_ctx:
            profile = f"{profile}\n\n## 你所在的城市：{_cprof.get('city', _region)}\n{_city_ctx}"

    loop = asyncio.get_running_loop()
    if _cprof:
        weather_call = loop.run_in_executor(
            None, _fetch_weather_brief,
            _cprof["lat"], _cprof["lon"], _cprof["city"])
    else:
        weather_call = loop.run_in_executor(None, _fetch_weather_brief)
    # Live local search builds Chinese queries, so only run it for CN
    # personas; EN personas stay vague (the prompt handles the empty case).
    if is_zh:
        sig_city = _cprof["city"] if _cprof else "Shanghai"
        signals_call = loop.run_in_executor(None, _gather_realtime_signals, sig_city)
        weather, realtime_signals = await asyncio.gather(weather_call, signals_call)
    else:
        weather = await weather_call
        realtime_signals = ""

    # Date context in the persona's home timezone (not the container's UTC),
    # plus language-specific mood / labels / live-search framing.
    now = timectx.now_in_bot_tz()
    holiday_info = _get_holiday_info(now)
    season = _season(now.month) if is_zh else (_season_th(now.month) if is_th else _season_en(now.month))
    # Mood inertia: yesterday's real emotional residue colors today's random
    # mood — a person who had a rough day doesn't wake up factory-reset.
    _bias = _yesterday_mood_bias(is_zh, is_th=is_th)

    # Persistent side-cast & personal mini-arcs (6.2)
    _occupation = _life_sim.resolve_companion_occupation(persona)
    side_cast_block = ""
    mini_arcs_block = ""
    try:
        side_cast_block = SideCastStore().format_for_planner(
            lang=lang_code,
            occupation=_occupation,
            country=_country,
        )
        arc_store = MiniArcStore()
        arc_store.increment_daily_progress(now.date().isoformat())
        mini_arcs_block = arc_store.format_for_planner(lang=lang_code)
    except Exception as exc:
        logger.debug("[Planner] life_world context skipped: %s", exc)

    if is_zh:
        mood = random.choice(_MOODS) + _bias
        date_str = now.strftime("%Y年%m月%d日")
        weekday = _WEEKDAYS_ZH[now.weekday()]
        realtime_block = (
            f"\n## 实时检索到的本地信息（一手资料，优先使用）\n{realtime_signals}\n"
            if realtime_signals else
            "\n## 实时检索\n（无实时检索结果——保持模糊，不要编造具体活动名称、嘉宾、地点）\n"
        )
    elif is_th:
        mood = random.choice(_MOODS_TH) + _bias
        date_str = now.strftime("%Y-%m-%d")
        weekday = _WEEKDAYS_TH[now.weekday()]
        realtime_block = (
            f"\n## ข้อมูลกิจกรรมใกล้เคียง\n{realtime_signals}\n"
            if realtime_signals else
            "\n## กิจกรรมในพื้นที่\n(ไม่มีข้อมูลสด — ให้เขียนแบบกลางๆ ไม่ต้องแต่งชื่อคอนเสิร์ตหรืองานอีเวนต์ปลอมๆ)\n"
        )
    else:
        mood = random.choice(_MOODS_EN) + _bias
        date_str = now.strftime("%B %d, %Y")
        weekday = now.strftime("%A")
        realtime_block = (
            f"\n## Live local info (first-hand — prefer this)\n{realtime_signals}\n"
            if realtime_signals else
            "\n## Live search\n(No live results — stay vague; don't invent specific "
            "event names, performers, or addresses.)\n"
        )

    world_block = ""
    if side_cast_block or mini_arcs_block:
        world_block = (
            f"\n## Persistent Side-Cast & Regular Spots (keep exact names)\n{side_cast_block}\n"
            f"\n## Ongoing Multi-Day Personal Mini-Arcs (continue naturally today)\n{mini_arcs_block}\n"
        )

    rel_stage, _dating_confirmed = _get_relationship_stage()
    rel_stage_rule = _build_relationship_stage_rule(rel_stage, lang_code)
    _country_upper = (_country or "").strip().upper()
    _is_student = _occupation == "student"

    if is_zh:
        _occ_rule_zh = (
            "\n- 你的身份是在读学生，工作日安排请围绕上课、自习、社团与宿舍日常，不要出现上班、同事或办公室内容。"
            if _is_student else ""
        )
        prompt = f"""你要为自己规划今天一整天的日程。你就是下面这个角色，请完全代入。
这份日程用于系统实时查询你当下「在做什么、在哪里、方不方便回复」。

## 你的核心性格
{soul[:600]}

## 你的人设
{persona[:500]}

## 你的生活背景
{profile}
{world_block}
## 今天的信息
- 日期：{date_str}（{weekday}）
- 季节：{season}
- 节假日：{holiday_info}
- {weather}
- 今天的精神状态：{mood}
{realtime_block}
{rel_stage_rule}

## 输出格式要求（严格输出 JSON 对象，不要 markdown 解释）
请从 07:00 到次日 00:30 规划至少 24 个连贯时间段（覆盖清醒到睡觉），时间顺序递增：
{{
  "mood": "{mood}",
  "slots": [
    {{
      "start": "07:30",
      "end": "08:15",
      "activity": "刚被闹钟吵醒，磨蹭着起床冲了杯冰美式",
      "location": "家里卧室/厨房",
      "availability": "free"
    }}
  ]
}}

`availability` 仅限：
- `"free"`: 闲着/刷手机/休息，秒回聊天
- `"light_busy"`: 轻松做事/吃东西/散步，可以正常回
- `"busy"`: 专注工作/开会/赶工，回复会变短或稍晚
- `"commuting"`: 通勤/坐车/路上
- `"sleeping"`: 睡觉/已睡着
请把上述固定人物与连载小日常（Mini-Arcs）自然安排进今天的格子里。{_occ_rule_zh}只输出合法 JSON。
"""
    elif is_th:
        if _country_upper == "JP":
            _locale_rule_th = (
                "ใส่รายละเอียดการใช้ชีวิตในเมืองญี่ปุ่นให้สมจริง (เช่น เดินหรือขึ้นรถไฟในเมือง แวะร้านสะดวกซื้อหรือคาเฟ่ประจำ ช่วงเวลาเข้านอน 00:00-01:00)"
            )
        elif _country_upper and _country_upper not in ("TH", "OTHER"):
            _locale_rule_th = (
                "ใส่รายละเอียดการเดินทาง ร้านประจำ และบรรยากาศให้ตรงกับประเทศ/เมืองที่เธออาศัยอยู่ รวมถึงเวลาเข้านอน 00:00-01:00"
            )
        else:
            _locale_rule_th = (
                "ใส่รายละเอียดที่เป็นธรรมชาติ (เช่น เดินทาง BTS/MRT, ซื้อกาแฟร้านประจำ, ช่วงพักเบรกสั้นๆ, เวลาเข้านอน 00:00-01:00)"
            )

        if _is_student:
            _occ_rule_th = (
                "วันจันทร์-ศุกร์ให้เป็นจังหวะของนักเรียน/นักศึกษา (เข้าคลาสเรียน อ่านหนังสือที่ห้องสมุด/คาเฟ่ พักเที่ยงกับเพื่อน/รุ่นพี่ชมรม กิจกรรมหอพัก) "
                "**ห้าม**เขียนว่าทำงานออฟฟิศ ประชุมงาน หรือกินข้าวกับเพื่อนร่วมงานเด็ดขาด ส่วนเสาร์-อาทิตย์ให้ตื่นสายและชิลขึ้น"
            )
        else:
            _occ_rule_th = (
                "วันจันทร์-ศุกร์ให้มีจังหวะงานตรงกับอาชีพในโปรไฟล์ (พักเที่ยง ช่วงยุ่งติดพัน ช่วงพักเบรกสั้นๆ) ส่วนเสาร์-อาทิตย์ให้ตื่นสายและชิลขึ้น"
            )

        prompt = f"""วางแผนตารางชีวิตทั้งวันของตัวเธอเองตั้งแต่ตื่นนอนจนเข้านอน โดยสวมบทบาทตามตัวตนด้านล่างนี้ให้สมจริงที่สุด
ตารางนี้จะถูกใช้เช็กแบบเรียลไทม์ว่า "ตอนนี้เธอกำลังทำอะไร อยู่ที่ไหน และว่างตอบแชทแค่ไหน"

## นิสัยหลักของเธอ
{soul[:600]}

## บุคลิกและโปรไฟล์
{persona[:500]}

## ข้อมูลชีวิตประจำวัน
{profile}
{world_block}
## ข้อมูลวันนี้
- วันที่: {date_str} ({weekday})
- ฤดูกาล: {season}
- วันสำคัญ/วันหยุด: {holiday_info}
- {weather}
- อารมณ์วันนี้: {mood}
{realtime_block}

## กติกาความสมจริง
1. {_locale_rule_th}
2. {_occ_rule_th}
3. ถักทอตัวละครรอง (Side-Cast) และเรื่องราวต่อเนื่อง (Mini-Arcs) ด้านบนให้ดำเนินต่อในวันนี้ด้วย
4. ช่วงดึกตั้งแต่ 21:30 น. เป็นต้นไป ให้เป็นกิจกรรมพักผ่อนเบาๆ ในห้อง/หอ เตรียมเข้านอน ไม่เริ่มงานใหญ่หรือออกไปข้างนอกแล้ว

{rel_stage_rule}

## รูปแบบผลลัพธ์ (ตอบเป็น JSON Object เท่านั้น ห้ามมีคำอธิบายอื่น)
สร้างอย่างน้อย 24 ช่วงเวลาเรียงตามเวลาจริงตั้งแต่ 07:00 จนถึงช่วงนอน (~00:30):
{{
  "mood": "{mood}",
  "slots": [
    {{
      "start": "07:30",
      "end": "08:15",
      "activity": "เพิ่งงัวเงียตื่นจากนาฬิกาปลุก เดินไปชงกาแฟเย็น",
      "location": "ห้องพัก",
      "availability": "free"
    }}
  ]
}}

ค่า `availability` ใช้ได้เฉพาะ 5 ค่านี้:
- `"free"`: ว่างมาก พักผ่อน เล่นมือถือ คุยเพลิน
- `"light_busy"`: ทำอะไรเบาๆ กินข้าว เดินเล่น พอตอบแชทได้เรื่อยๆ
- `"busy"`: ติดงาน/เข้าเรียน โฟกัสจริงจัง (ตอบสั้นหรือตอบช้าลง)
- `"commuting"`: กำลังเดินทาง รถติด นั่งรถไฟฟ้า
- `"sleeping"`: หลับ/เข้านอนแล้ว
ตอบกลับเป็น JSON ที่ถูกต้องเท่านั้น
"""
    else:
        _occ_rule_en = (
            "\n- Since you are a student, structure weekday slots around classes, studying, campus/cafe breaks, and dorm life — never office work or coworkers."
            if _is_student else ""
        )
        prompt = f"""You're planning your whole day for yourself from waking (~07:00) until bedtime (~00:30).
This structured schedule powers live status checks ("what am I doing right now, where am I, and how available am I to text?").

## Your core personality
{soul[:600]}

## Your persona
{persona[:500]}

## Your life background
{profile}
{world_block}
## Today
- Date: {date_str} ({weekday})
- Season: {season}
- Holidays: {holiday_info}
- {weather}
- Today's mood: {mood}
{realtime_block}
{rel_stage_rule}

## Requirements
- Create at least 24 chronological slots covering 07:00 through sleep (~00:30), with concrete sensory/daily details matching your job, city, weather, side-cast characters, and ongoing mini-arcs.{_occ_rule_en}
- Output VALID JSON ONLY (no commentary outside JSON):
{{
  "mood": "{mood}",
  "slots": [
    {{
      "start": "07:30",
      "end": "08:15",
      "activity": "Waking up slowly, making iced coffee by the window",
      "location": "Apartment",
      "availability": "free"
    }}
  ]
}}

Allowed `availability` values ONLY:
- `"free"` (relaxed / scrolling / ready to chat)
- `"light_busy"` (light tasks, eating, casual work)
- `"busy"` (focused work, meeting, deadline)
- `"commuting"` (in transit)
- `"sleeping"` (asleep / bedtime)
"""

    try:
        messages = [{"role": "user", "content": prompt}]
        response = await loop.run_in_executor(None, provider.chat, messages, [])
        content = (response.choices[0].message.content or "").strip()

        plan = _life_sim.parse_llm_plan_output(
            content,
            date_str=now.date().isoformat(),
            mood=mood,
            weather=weather,
            holiday=holiday_info,
            relationship_stage=rel_stage,
        )
        jp, mp = _life_sim.save_structured_plan(plan, lang=lang_code)

        logger.info(
            "[Planner] Successfully generated today's structured schedule (%d slots) → %s & %s",
            len(plan.slots), jp, mp,
        )

        # Monthly relationship distillation (1st of month / bootstrap) — makes
        # the persona itself evolve with the relationship. Runs in a thread so
        # its sync LLM call doesn't block the loop.
        try:
            await asyncio.to_thread(_maybe_distill_relationship, provider, now, is_zh)
        except Exception as exc:
            logger.debug("[Planner] distillation hook skipped: %s", exc)
    except Exception as exc:
        logger.error("[Planner] Failed to generate daily plan: %s", exc, exc_info=True)


# ── Scheduler registration ───────────────────────────────────────────────────

def register_daily_planner(
    scheduler: AsyncIOScheduler,
    provider: LLMProvider,
) -> None:
    """Register the daily planner cron job (runs at 00:01 persona local time)."""
    tz_arg = None
    try:
        from zoneinfo import ZoneInfo
        tz_arg = ZoneInfo(timectx.bot_timezone())
    except Exception:
        tz_arg = None
    trigger = CronTrigger(hour=0, minute=1, timezone=tz_arg)
    scheduler.add_job(
        generate_daily_plan,
        trigger=trigger,
        id="daily_planner",
        args=[provider],
        replace_existing=True,
    )
    tz_label = getattr(trigger, "timezone", None) or getattr(scheduler, "timezone", "default")
    logger.info("[Planner] Daily planner registered (runs at 00:01 %s).", tz_label)
