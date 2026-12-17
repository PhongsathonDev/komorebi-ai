"""Unit & integration tests for Phase 9.3:
- Student occupation side-cast seeding, JP locale context, and auto-heal
- Circadian fallback life-status injection even when has_plan=False + late-night rule (21:30+)
- Today's Self-State Ledger (today_state_claims) in TurnSidecar & Agent volatile context
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from herandhim import config
from herandhim.core import life_sim
from herandhim.core.agent import Agent
from herandhim.core.life_sim import TodayStateLedger
from herandhim.core.life_world import SideCastStore
from herandhim.core.llm.base import LLMProvider
from herandhim.core.storage import StorageManager
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.scheduler import planner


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
    def __init__(self, reply: str = "อือ เข้าใจแล้ว", sidecar_json: str = "{}") -> None:
        self.reply = reply
        self.sidecar_json = sidecar_json

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        if "unified post-turn analysis sidecar" in sys_txt:
            return _msg_resp(self.sidecar_json)
        return _msg_resp(self.reply)


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERANDHIM_HOME", str(home))
    config.reset()
    StorageManager.reset_for_tests()
    yield home
    StorageManager.reset_for_tests()
    config.reset()


def _write_cfg(home: Path, data: dict) -> None:
    cfg_path = home / "herandhim.json"
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    config.load(str(cfg_path), force=True)


# ── 1. Student Side-Cast Seeding, JP Context & Auto-Heal ─────────────────────


def test_student_jp_side_cast_seeds_campus_friends_not_coworkers(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "companionOccupation": "student",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
        },
    })
    store = SideCastStore()
    seeded = store.load(lang="th")
    roles = {c["role"] for c in seeded["characters"]}
    names = {c["name"] for c in seeded["characters"]}
    place_names = " ".join(p["name"] for p in seeded["places"])

    assert "coworker" not in roles
    assert "club_senior" in roles
    assert "พี่ต้น" not in names
    assert "ปากซอย" not in place_names
    assert "Kissa Komorebi" in place_names or "ห้องสมุด" in place_names

    volatile = store.format_for_volatile(lang="th")
    assert "coworker" not in volatile
    assert "club_senior" in volatile


def test_student_detected_from_persona_md_when_config_missing(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {"agent": {"language": "th"}, "companion": {"companionCountry": "TH"}})
    persona_dir = isolated_home / "context" / "persona"
    persona_dir.mkdir(parents=True, exist_ok=True)
    (persona_dir / "persona.md").write_text(
        "# ชิโอริ\n\n## อาชีพ\nนักศึกษาปี 3 คณะศิลปศาสตร์\n",
        encoding="utf-8",
    )

    assert life_sim.resolve_companion_occupation() == "student"
    seeded = SideCastStore().load(lang="th")
    roles = {c["role"] for c in seeded["characters"]}
    assert "coworker" not in roles
    assert "club_senior" in roles


def test_side_cast_auto_heals_legacy_coworkers_for_students(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "companionOccupation": "student",
            "companionCountry": "JP",
        },
    })
    legacy_path = isolated_home / "context" / "life" / "side_cast.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "characters": [
                    {"name": "เมย์", "role": "best_friend", "traits": "เพื่อนสนิทสายกิน"},
                    {"name": "พี่ต้น", "role": "coworker", "traits": "รุ่นพี่ที่ทำงานใจดีแต่ชอบโยนไฟล์ด่วน"},
                    {"name": "Sam", "role": "coworker", "traits": "Friendly senior teammate"},
                    {"name": "周哥", "role": "coworker", "traits": "平时很照顾人的同事"},
                ],
                "places": [
                    {"name": "ร้านกาแฟปากซอย (Baanbrew)", "kind": "regular_cafe", "note": "ร้านประจำ"},
                ],
                "pet": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = SideCastStore()
    volatile = store.format_for_volatile(lang="th")
    assert "coworker" not in volatile
    assert "club_senior" in volatile
    assert "ปากซอย" not in volatile

    reloaded = json.loads(legacy_path.read_text(encoding="utf-8"))
    for ch in reloaded["characters"]:
        if ch["name"] in ("พี่ต้น", "Sam", "周哥"):
            assert ch["role"] == "club_senior"
            assert "ที่ทำงาน" not in ch["traits"]
    assert reloaded["places"][0]["kind"] == "study_cafe"
    assert "Kissa Komorebi" in reloaded["places"][0]["name"]


# ── 2. Circadian Fallback (has_plan=False) & Late-Night Rule ─────────────────


def test_circadian_fallback_student_and_directive_emitted_when_no_plan(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {"companionOccupation": "student", "companionCountry": "JP"},
    })

    # Weekday afternoon with NO today_plan.json
    weekday_2pm = datetime(2026, 12, 16, 14, 0)
    status = life_sim.get_current_activity(weekday_2pm)
    assert status["has_plan"] is False
    assert status["occupation"] == "student"
    assert any(k in status["activity"] for k in ("เรียน", "อ่านหนังสือ", "ห้องสมุด"))

    directive = life_sim.build_life_status_directive(status, busy_mode_active=False, is_thai=True)
    assert directive != ""
    assert "14:00" in directive
    assert "นักเรียน/นักศึกษา" in directive
    assert "ห้ามอ้างว่าทำงานออฟฟิศ" in directive
    assert "กฎเวลาช่วงดึก" not in directive


def test_late_night_rule_triggers_at_2130_onwards(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {"companionOccupation": "student"},
    })

    # 21:29 -> NOT late-night yet
    st_2129 = life_sim.get_current_activity(datetime(2026, 12, 16, 21, 29))
    dir_2129 = life_sim.build_life_status_directive(st_2129, busy_mode_active=False, is_thai=True)
    assert "กฎเวลาช่วงดึก" not in dir_2129

    # 21:30 -> late-night rule active
    st_2130 = life_sim.get_current_activity(datetime(2026, 12, 16, 21, 30))
    dir_2130 = life_sim.build_life_status_directive(st_2130, busy_mode_active=False, is_thai=True)
    assert "21:30" in dir_2130
    assert "พรุ่งนี้" in dir_2130

    # 23:20 -> late-night rule active in English too
    st_2320 = life_sim.get_current_activity(datetime(2026, 12, 16, 23, 20))
    dir_en = life_sim.build_life_status_directive(st_2320, busy_mode_active=False, is_thai=False)
    assert "Late-night rule" in dir_en
    assert "tomorrow" in dir_en


def test_planner_prompt_respects_student_and_jp(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "companionOccupation": "student",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
        },
    })
    payload = json.dumps({
        "mood": "สดใส",
        "slots": [{"start": "08:00", "end": "23:00", "activity": "เข้าเรียนและอ่านหนังสือ", "availability": "free"}],
    }, ensure_ascii=False)
    prov = MagicMock()
    prov.chat.return_value = _msg_resp(payload)
    with patch("herandhim.scheduler.planner._fetch_weather_brief", return_value="10°C"):
        asyncio.run(planner.generate_daily_plan(prov))

    prompt_sent = prov.chat.call_args[0][0][0]["content"]
    assert "นักเรียน/นักศึกษา" in prompt_sent
    assert "พักเที่ยงกับเพื่อนร่วมงาน" not in prompt_sent
    assert "BTS/MRT" not in prompt_sent
    assert "ญี่ปุ่น" in prompt_sent
    assert "ยูอิ" in prompt_sent


# ── 3. Today's Self-State Ledger (Sidecar + Persistence + Agent Volatile) ────


def test_turn_sidecar_parses_today_state_claims_and_backcompat() -> None:
    minimal = TurnSidecar.parse('{"sentiment": "neutral", "intensity": 0.1}')
    assert minimal.today_state_claims == []

    rich = TurnSidecar.parse(json.dumps({
        "sentiment": "positive",
        "intensity": 0.4,
        "today_state_claims": [
            " อาบน้ำเสร็จแล้ว ",
            "อาบน้ำเสร็จแล้ว",
            "บอกว่าจะเข้านอนแล้ว",
            "",
            True,
            "วันนี้ไม่ได้ออกไปไหน",
        ],
    }, ensure_ascii=False))
    assert rich.today_state_claims == [
        "อาบน้ำเสร็จแล้ว",
        "บอกว่าจะเข้านอนแล้ว",
        "วันนี้ไม่ได้ออกไปไหน",
    ]


def test_today_state_ledger_cap_session_isolation_and_day_rollover(isolated_home: Path) -> None:
    ledger = TodayStateLedger()
    day1 = datetime(2026, 12, 16, 22, 10)
    day2 = datetime(2026, 12, 17, 8, 30)

    # Deduplicate + cap at 8 claims per day
    claims_10 = [f"กิจกรรมที่ {i}" for i in range(1, 11)]
    saved = ledger.record_claims(claims_10 + ["กิจกรรมที่ 10"], session_id="line:U1", now=day1)
    assert len(saved) == 8
    assert saved[0] == "กิจกรรมที่ 3"
    assert saved[-1] == "กิจกรรมที่ 10"

    # Session isolation
    assert ledger.get_claims(session_id="line:U2", now=day1) == []

    # Same day returns persisted claims
    assert len(TodayStateLedger().get_claims(session_id="line:U1", now=day1)) == 8

    # New day resets cleanly
    assert TodayStateLedger().get_claims(session_id="line:U1", now=day2) == []
    ledger.record_claims(["ตื่นนอนแล้ว"], session_id="line:U1", now=day2)
    assert TodayStateLedger().get_claims(session_id="line:U1", now=day2) == ["ตื่นนอนแล้ว"]


def test_agent_injects_today_state_claims_across_turns_and_resets_next_day(isolated_home: Path) -> None:
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "companionOccupation": "student",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
            "userCountry": "TH",
            "userLanguage": "th",
            "syncClockWithUser": True,
        },
    })

    sidecar_payload = json.dumps({
        "sentiment": "positive",
        "intensity": 0.4,
        "topic": "bedtime",
        "summary": "กำลังจะนอนแล้ว",
        "follow_up": False,
        "today_state_claims": ["อาบน้ำเสร็จแล้ว", "บอกว่าจะเข้านอนแล้ว"],
    }, ensure_ascii=False)

    prov = _DummyProvider(
        reply="อาบน้ำเสร็จแล้ว เดี๋ยวเค้าก็จะเข้านอนแล้วนะ ฝันดีล่วงหน้าเลย",
        sidecar_json=sidecar_payload,
    )
    agent = Agent(provider=prov, verbose=False, session_id="line:U93")

    day1_late = datetime(2026, 12, 16, 23, 15, tzinfo=ZoneInfo("Asia/Bangkok"))
    with patch("herandhim.core.timectx.now_in_bot_tz", return_value=day1_late):
        agent.chat("ทำไรอยู่")
        agent._bg_executor.shutdown(wait=True)

        volatile_turn2 = agent._build_volatile_context()
        assert "อาบน้ำเสร็จแล้ว" in volatile_turn2
        assert "บอกว่าจะเข้านอนแล้ว" in volatile_turn2
        assert "ห้ามทำซ้ำ" in volatile_turn2
        assert "ไหนบอกจะนอนไง" in volatile_turn2
        # Also verifies circadian fallback + late-night rule + student side-cast in same turn
        assert "23:15" in volatile_turn2
        assert "พรุ่งนี้" in volatile_turn2
        assert "coworker" not in volatile_turn2

    # Next day -> today_state_claims must reset automatically
    day2_morning = datetime(2026, 12, 17, 8, 30, tzinfo=ZoneInfo("Asia/Bangkok"))
    with patch("herandhim.core.timectx.now_in_bot_tz", return_value=day2_morning):
        volatile_day2 = agent._build_volatile_context()
        assert "อาบน้ำเสร็จแล้ว" not in volatile_day2
        assert "บอกว่าจะเข้านอนแล้ว" not in volatile_day2
