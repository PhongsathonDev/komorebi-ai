"""Unit tests for Phase 9.2: syncClockWithUser mode and timezone separation in Agent & Proactive."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from herandhim import companion, config, onboard
from herandhim.channels.line_bot import LinePushQuota
from herandhim.core import life_sim, proactive_state, timectx
from herandhim.core.agent import Agent
from herandhim.core.llm.base import LLMProvider
from herandhim.core.memory.couple_culture import CoupleCultureStore
from herandhim.core.proactive_state import UserPresenceStore
from herandhim.core.session_store import SessionStore
from herandhim.core.storage import StorageManager
from herandhim.scheduler.proactive import ProactiveMessenger, _build_prompt
from herandhim.scheduler.selfie_task import SelfieScheduler
from herandhim.session_manager import SessionManager
from herandhim.web.app import create_app


def _msg_resp(content: str = "โอเค"):
    return MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=content,
                    tool_calls=None,
                    model_dump=lambda: {"role": "assistant", "content": content},
                )
            )
        ]
    )


class _DummyProvider(LLMProvider):
    def __init__(self, reply: str = "มอนิ่งนะ") -> None:
        self.reply = reply

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        if "unified post-turn analysis sidecar" in sys_txt:
            return _msg_resp("{}")
        return _msg_resp(self.reply)


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERANDHIM_HOME", str(home))
    config.reset()
    StorageManager.reset_for_tests()
    with proactive_state._lock:
        proactive_state._unanswered.clear()
    yield home
    StorageManager.reset_for_tests()
    with proactive_state._lock:
        proactive_state._unanswered.clear()
    config.reset()


def _write_cfg(home: Path, data: dict) -> None:
    cfg_path = home / "herandhim.json"
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    config.load(str(cfg_path), force=True)


_JP_TH_CHOICES = {
    "userName": "เปเปอร์",
    "userGender": "male",
    "userAge": "26-35",
    "userCountry": "TH",
    "userLanguage": "th",
    "companionName": "ชิโอริ",
    "companionGender": "female",
    "companionAge": "18-25",
    "companionOccupation": "student",
    "companionCountry": "JP",
    "companionRegion": "Tokyo",
    "archetype": "playful",
    "dynamic": "romance",
    "tone": "sweet",
    "proactivity": "attentive",
    "stress": "listen",
    "deepTalk": "everyday",
}


# ── 1. timectx.user_timezone & syncClockWithUser resolution ───────────────────


def test_user_timezone_fallbacks_for_line_without_browser_tz(isolated_home: Path) -> None:
    # 1. Explicit userCountry=TH without user.timezone or contextvar -> Asia/Bangkok
    _write_cfg(isolated_home, {"companion": {"userCountry": "TH", "userLanguage": "en"}})
    assert timectx.user_timezone() == "Asia/Bangkok"

    # 2. userCountry=OTHER (or missing), primary language=th -> Asia/Bangkok fallback
    _write_cfg(isolated_home, {"agent": {"language": "th"}, "companion": {"userCountry": "OTHER"}})
    assert timectx.user_timezone() == "Asia/Bangkok"

    # 3. Contextvar overrides config
    tok = timectx.set_current_timezone("America/New_York")
    try:
        assert timectx.user_timezone() == "America/New_York"
    finally:
        timectx._current_timezone.reset(tok)

    # 4. Non-TH without user.timezone or userCountry -> None
    _write_cfg(isolated_home, {"agent": {"language": "en"}, "companion": {"userCountry": "OTHER"}})
    assert timectx.user_timezone() is None


def test_sync_clock_default_true_keeps_japan_culture_with_bangkok_clock(isolated_home: Path) -> None:
    # Even without browser userTimezone and with userCountry="OTHER", Thai user gets Asia/Bangkok
    cleaned = companion.apply_choices({**_JP_TH_CHOICES, "userCountry": "OTHER"})
    assert cleaned["syncClockWithUser"] is True

    saved = json.loads((isolated_home / "herandhim.json").read_text(encoding="utf-8"))
    assert saved["companion"]["companionCountry"] == "JP"
    assert saved["companion"]["companionRegion"] == "Tokyo"
    assert saved["companion"]["syncClockWithUser"] is True
    assert saved["agent"]["culture"] == "jp"
    assert saved["user"]["timezone"] == "Asia/Bangkok"
    assert saved["persona"]["timezone"] == "Asia/Bangkok"

    assert timectx.user_timezone() == "Asia/Bangkok"
    assert timectx.bot_timezone() == "Asia/Bangkok"


def test_sync_clock_false_uses_companion_home_timezone(isolated_home: Path) -> None:
    cleaned = companion.apply_choices({**_JP_TH_CHOICES, "syncClockWithUser": False})
    assert cleaned["syncClockWithUser"] is False

    saved = json.loads((isolated_home / "herandhim.json").read_text(encoding="utf-8"))
    assert saved["companion"]["companionCountry"] == "JP"
    assert saved["agent"]["culture"] == "jp"
    assert saved["user"]["timezone"] == "Asia/Bangkok"
    assert saved["persona"]["timezone"] == "Asia/Tokyo"

    assert timectx.user_timezone() == "Asia/Bangkok"
    assert timectx.bot_timezone() == "Asia/Tokyo"


def test_onboard_save_config_respects_sync_clock_default(isolated_home: Path) -> None:
    cfg = {
        "companion": {
            "userLanguage": "th",
            "companionCountry": "JP",
            "companionRegion": "Osaka",
            "userCountry": "TH",
        },
        "llm": {"provider": "deepseek", "deepseek": {"apiKey": "sk-test"}},
    }
    out = onboard._save_config(cfg, None)
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["companion"]["syncClockWithUser"] is True
    assert saved["agent"]["culture"] == "jp"
    assert saved["user"]["timezone"] == "Asia/Bangkok"
    assert saved["persona"]["timezone"] == "Asia/Bangkok"


# ── 2. agent._build_volatile_context separation of distance vs clock gap ──────


def test_agent_volatile_separates_country_distance_from_clock_gap(isolated_home: Path) -> None:
    # Case A: syncClockWithUser=True (JP + TH, both clocks Asia/Bangkok)
    companion.apply_choices(_JP_TH_CHOICES)
    agent = Agent(provider=_DummyProvider(), verbose=False, session_id="line:U92a")
    volatile_synced = agent._build_volatile_context()

    assert "Your local time (Asia/Bangkok):" in volatile_synced
    assert "The USER's local time" not in volatile_synced
    assert "hours apart" not in volatile_synced
    assert "Tokyo, JP" in volatile_synced
    assert "physically far apart" in volatile_synced
    assert "NEVER say there is a time difference" in volatile_synced

    # Case B: syncClockWithUser=False (Asia/Tokyo vs Asia/Bangkok)
    companion.apply_choices({**_JP_TH_CHOICES, "syncClockWithUser": False})
    agent_async = Agent(provider=_DummyProvider(), verbose=False, session_id="line:U92b")
    volatile_unsynced = agent_async._build_volatile_context()

    assert "Your local time (Asia/Tokyo):" in volatile_unsynced
    assert "The USER's local time (Asia/Bangkok):" in volatile_unsynced
    assert "about 2 hours apart" in volatile_unsynced
    assert "Time anchoring" in volatile_unsynced


# ── 3. proactive.py & SelfieScheduler when syncClockWithUser=False ────────────


def test_proactive_unsynced_blocks_0600_bangkok_quiet_hours_and_1005_lunch(isolated_home: Path) -> None:
    _write_cfg(
        isolated_home,
        {
            "agent": {"language": "th", "culture": "jp"},
            "companion": {
                "userLanguage": "th",
                "userCountry": "TH",
                "companionCountry": "JP",
                "companionRegion": "Tokyo",
                "syncClockWithUser": False,
            },
            "persona": {"timezone": "Asia/Tokyo"},
            "user": {"timezone": "Asia/Bangkok"},
            "proactive": {"enabled": True, "dReflection": False, "quietStart": 0, "quietEnd": 8, "maxDaily": 6},
        },
    )

    store_s = SessionStore(str(isolated_home / "sessions"))
    prov = _DummyProvider("สายๆ แล้ว ทำไรอยู่")
    sm = SessionManager(
        store=store_s,
        agent_factory=lambda sid: Agent(provider=prov, session_id=sid, verbose=False),
    )
    agent = sm.get_or_create("line:Uunsync")
    agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})  # dating stage

    # Seed couple rituals (lunch guess is hour=11, window=90 -> 11:00..12:30)
    CoupleCultureStore().seed_default_rituals(is_thai=True)

    # Set companion's Tokyo schedule: 08:00 free, 12:00 free
    plan = life_sim.parse_llm_plan_output(
        json.dumps({
            "slots": [
                {"start": "07:00", "end": "11:00", "activity": "ตื่นนอนแต่งตัว", "availability": "free"},
                {"start": "11:30", "end": "13:00", "activity": "พักเที่ยงที่มหาลัย", "availability": "free"},
            ]
        }, ensure_ascii=False),
        date_str="2026-12-16",
    )
    life_sim.save_structured_plan(plan, lang="th")

    line_bot = MagicMock()
    line_bot._session_id.side_effect = lambda uid: f"line:{uid}"
    line_bot.quota = LinePushQuota(path=isolated_home / "quota.json", monthly_cap=100)
    line_bot.send_message = AsyncMock(return_value=True)

    pm = ProactiveMessenger(session_manager=sm, line_bot=line_bot)

    # 1) 06:00 Bangkok == 08:00 Tokyo -> MUST be blocked by user quiet_hours (00:00-08:00)
    bkk_0600 = datetime(2026, 12, 16, 6, 0, tzinfo=ZoneInfo("Asia/Bangkok"))
    with patch("herandhim.scheduler.proactive.random.random", return_value=0.0):
        asyncio.run(pm._tick("Uunsync", channel="line", now=bkk_0600))
    line_bot.send_message.assert_not_awaited()

    # 2) 10:05 Bangkok == 12:05 Tokyo -> NOT quiet hours, NOT lunch time for user!
    #    - couple_ritual "ทายเมนูข้าวเที่ยง" (11:00..12:30) must NOT fire at 10:05 Thai time.
    #    - prompt must reflect 10:05 ("สายๆ แล้ว"), NOT noon ("ใกล้เที่ยง ได้เวลาพักกินข้าวแล้ว").
    bkk_1005 = datetime(2026, 12, 16, 10, 5, tzinfo=ZoneInfo("Asia/Bangkok"))
    captured_prompts: list[str] = []

    def _spy_proactive(ag, prompt):
        captured_prompts.append(prompt)
        return "สายๆ แล้ว ทำไรอยู่"

    with patch("herandhim.scheduler.proactive._proactive_chat", side_effect=_spy_proactive), \
         patch("herandhim.scheduler.proactive.random.random", return_value=0.0), \
         patch.object(pm, "_maybe_send_selfie", AsyncMock()):
        asyncio.run(pm._tick("Uunsync", channel="line", now=bkk_1005))

    line_bot.send_message.assert_awaited_once()
    assert len(captured_prompts) == 1
    sent_prompt = captured_prompts[0]
    assert "10:05" in sent_prompt
    assert "ใกล้เที่ยง" not in sent_prompt
    assert "ทายเมนูข้าวเที่ยง" not in sent_prompt
    assert "12:05" not in sent_prompt

    # 3) Verify UserPresenceStore recorded proactive send in user_tz (10:05), not bot_tz (12:05)
    raw_presence = json.loads((isolated_home / "context" / "proactive_presence.json").read_text(encoding="utf-8"))
    last_pro = raw_presence["sessions"]["line:Uunsync"]["last_proactive_at"]
    assert last_pro == "2026-12-16T10:05:00"


def test_proactive_unsynced_uses_bot_tz_for_companion_schedule_and_selfie_quiet_hours(isolated_home: Path) -> None:
    _write_cfg(
        isolated_home,
        {
            "agent": {"language": "th"},
            "companion": {"userLanguage": "th", "userCountry": "TH", "companionCountry": "JP", "syncClockWithUser": False},
            "persona": {"timezone": "Asia/Tokyo"},
            "user": {"timezone": "Asia/Bangkok"},
            "proactive": {"enabled": True, "dReflection": False, "quietStart": 0, "quietEnd": 8, "maxDaily": 6},
            "selfie": {"enabled": True, "schedule": ["08:00"], "lineUserId": "Uselfie"},
            "skills": {"seedream": {"apiKey": "ark-key"}},
        },
    )

    # At 10:05 Bangkok == 12:05 Tokyo, companion's Tokyo schedule is BUSY (11:30-13:00),
    # even though 10:05 is free. Checkin must be blocked by companion_busy!
    plan = life_sim.parse_llm_plan_output(
        json.dumps({
            "slots": [
                {"start": "09:00", "end": "11:00", "activity": "ว่างอยู่", "availability": "free"},
                {"start": "11:30", "end": "13:00", "activity": "เข้าเรียนคาบสำคัญ", "availability": "busy"},
            ]
        }, ensure_ascii=False),
        date_str="2026-12-16",
    )
    life_sim.save_structured_plan(plan, lang="th")

    store_s = SessionStore(str(isolated_home / "sessions"))
    sm = SessionManager(
        store=store_s,
        agent_factory=lambda sid: Agent(provider=_DummyProvider(), session_id=sid, verbose=False),
    )
    line_bot = MagicMock()
    line_bot._session_id.side_effect = lambda uid: f"line:{uid}"
    line_bot.quota = LinePushQuota(path=isolated_home / "quota.json", monthly_cap=100)
    line_bot.send_message = AsyncMock(return_value=True)
    line_bot.send_photo = AsyncMock(return_value=True)

    pm = ProactiveMessenger(session_manager=sm, line_bot=line_bot)
    bkk_1005 = datetime(2026, 12, 16, 10, 5, tzinfo=ZoneInfo("Asia/Bangkok"))
    with patch("herandhim.scheduler.proactive.random.random", return_value=0.0):
        asyncio.run(pm._tick("Ubusy", channel="line", now=bkk_1005))
    line_bot.send_message.assert_not_awaited()

    # SelfieScheduler at 06:00 Bangkok (08:00 Tokyo) must also respect user quiet_hours
    ss = SelfieScheduler(line_bot=line_bot)
    bkk_0600 = datetime(2026, 12, 16, 6, 0, tzinfo=ZoneInfo("Asia/Bangkok"))
    with patch("herandhim.scheduler.selfie_task.take_selfie") as mock_take:
        asyncio.run(ss._fire(now=bkk_0600))
        mock_take.assert_not_called()


def test_build_prompt_time_slot_respects_user_hour() -> None:
    prompt_1005 = _build_prompt(datetime(2026, 12, 16, 10, 5))
    assert "10:05" in prompt_1005
    assert "ใกล้เที่ยง" not in prompt_1005
    assert "lunch time" not in prompt_1005


# ── 4. Web Settings API & index.html contracts ────────────────────────────────


def test_web_config_api_syncs_persona_timezone_when_toggling_sync_clock(isolated_home: Path) -> None:
    companion.apply_choices(_JP_TH_CHOICES)
    cfg = config.as_dict()
    cfg["llm"] = {"provider": "deepseek", "deepseek": {"apiKey": "sk-test"}}
    _write_cfg(isolated_home, cfg)

    app = create_app(provider=_DummyProvider())
    client = TestClient(app)

    bad = client.post("/api/config", json={"patch": {"companion": {"syncClockWithUser": "no"}}})
    assert bad.status_code == 400

    # Turn off syncClockWithUser -> persona.timezone switches to Asia/Tokyo, culture stays jp
    res_off = client.post("/api/config", json={"patch": {"companion": {"syncClockWithUser": False}}})
    assert res_off.status_code == 200
    assert config.sync_clock_with_user() is False
    assert timectx.bot_timezone() == "Asia/Tokyo"
    assert timectx.user_timezone() == "Asia/Bangkok"
    assert config.get_str("agent", "culture") == "jp"

    # Turn back on -> persona.timezone syncs back to Asia/Bangkok
    res_on = client.post("/api/config", json={"patch": {"companion": {"syncClockWithUser": True}}})
    assert res_on.status_code == 200
    assert config.sync_clock_with_user() is True
    assert timectx.bot_timezone() == "Asia/Bangkok"


def test_index_html_has_sync_clock_controls() -> None:
    html = (Path(__file__).resolve().parent.parent / "herandhim" / "web" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert "cfg-companion-syncClockWithUser" in html
    assert "syncClockWithUser" in html
