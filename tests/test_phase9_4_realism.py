"""Unit & integration tests for Phase 9.4:
- Thai anti-assistant-mode slop filtering & directive
- Mom-Mode Cooldown (count_recent_care_nagging + user_high_distress override)
- Anti-Mirroring & Personal Agency + Japan perspective in volatile prompt
- Onboard Thai persona.md without excessive health nagging
- Shortened/pet nickname detection in TurnSidecar -> CoupleCultureStore -> first-time volatile reaction nudge
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from herandhim import config, onboard
from herandhim.core.agent import Agent
from herandhim.core.llm.base import LLMProvider
from herandhim.core.memory.couple_culture import CoupleCultureStore
from herandhim.core.storage import StorageManager
from herandhim.core.thai_style import (
    build_thai_rhythm_directive,
    clean_thai_ai_slop,
    count_recent_care_nagging,
    load_thai_soul_template,
)
from herandhim.core.turn_sidecar import TurnSidecar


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


class _RecordingProvider(LLMProvider):
    def __init__(self, reply: str = "อือ เข้าใจแล้ว", sidecar_json: str = "{}") -> None:
        self.reply = reply
        self.sidecar_json = sidecar_json
        self.seen_system_prompts: list[str] = []
        self.seen_sidecar_user_prompts: list[str] = []

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        if "unified post-turn analysis sidecar" in sys_txt:
            user_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
            self.seen_sidecar_user_prompts.append(user_txt)
            return _msg_resp(self.sidecar_json)
        self.seen_system_prompts.append(sys_txt)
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


# ── 1. Assistant-Mode Slop Filtering ─────────────────────────────────────────


def test_clean_thai_ai_slop_strips_assistant_cliches_menu_and_bot_apology():
    assert clean_thai_ai_slop("โอเคเลย ถามมาได้เลย เดี๋ยวตอบให้") == "โอเคเลย"
    assert clean_thai_ai_slop("วันนี้ว่างนะ มีอะไรอยากรู้ถามมาได้เลยนะ เดี๋ยวเค้าตอบให้!") == "วันนี้ว่างนะ"
    assert clean_thai_ai_slop("มีอะไรอยากรู้ถามมาได้เลยนะ เดี๋ยวเค้าตอบให้!", allow_empty=True) == ""
    assert clean_thai_ai_slop("วันนี้ว่างนะ\nถามมาได้เลยนะ") == "วันนี้ว่างนะ"

    assert (
        clean_thai_ai_slop(
            "อยากคุยเรื่องไหนดี เรื่องเรียน เรื่องขนม หรือเรื่องอะไรก็ได้นะ",
            allow_empty=True,
        )
        == ""
    )
    assert (
        clean_thai_ai_slop("วันนี้เอาไงดี เรื่องเรียน เรื่องขนม หรือเรื่องอะไรก็ได้นะ")
        == "วันนี้เอาไงดี"
    )

    assert clean_thai_ai_slop("เอ้อ เราเพิ่งรู้ตัวว่าพูดผิดไป ขอโทษนะ") == "เอ้อ ขอโทษนะ"
    assert clean_thai_ai_slop("ขอโทษนะ เราเพิ่งรู้ตัวว่าพูดผิดไป", allow_empty=True) == ""

    # Natural human Thai self-correction is NOT stripped
    natural = "ไม่ใช่นะ จริงๆ เค้าจำผิดเองแหละ 555"
    assert clean_thai_ai_slop(natural) == natural


# ── 2. Mom-Mode Cooldown & count_recent_care_nagging ─────────────────────────


def test_count_recent_care_nagging_detects_patterns_within_window():
    msgs = [
        {"role": "assistant", "content": "ใส่เสื้อหนาๆ ด้วยนะข้างนอกหนาว"},
        {"role": "user", "content": "อืม"},
        {"role": "assistant", "content": "อย่าลืมใส่แมสก์กับเปิดเครื่องฟอกด้วยล่ะ"},
        {"role": "user", "content": "เค"},
        {"role": "assistant", "content": "อย่าฝืนตัวเองมากไปนะ อย่านอนดึก"},
        {"role": "user", "content": "ยังไม่ง่วง"},
        {"role": "assistant", "content": "อย่าเล่นมือถือเยอะนะ ต้องกินข้าวนะ พักผ่อนนะ"},
    ]
    assert count_recent_care_nagging(msgs, window=6) == 4
    assert count_recent_care_nagging(msgs, window=2) == 2

    # Assistant nagging outside window is ignored; user messages are ignored
    older_msgs = [
        {"role": "assistant", "content": "ใส่เสื้ออุ่นๆ นะ"},
        {"role": "user", "content": "ใส่แมสก์แล้ว อย่านอนดึกนะ"},
        {"role": "assistant", "content": "วันนี้อากาศดีจัง"},
        {"role": "assistant", "content": "เมื่อกี้แวะซื้อชาเขียวมัทฉะมา"},
    ]
    assert count_recent_care_nagging(older_msgs, window=2) == 0

    # Normal non-nagging chat must NOT trigger
    normal_msgs = [
        {"role": "assistant", "content": "วันนี้กินข้าวกับอะไรอะ"},
        {"role": "assistant", "content": "เมื่อคืนนอนดึกเหมือนกันเลย ดูซีรีส์เพลิน"},
        {"role": "assistant", "content": "เล่นมือถือจนแบตจะหมดแล้ว 555"},
    ]
    assert count_recent_care_nagging(normal_msgs, window=6) == 0


def test_build_thai_rhythm_directive_mom_mode_cooldown_and_anti_mirroring():
    # With recent nagging and no distress -> Mom-Mode Cooldown active
    d_cool = build_thai_rhythm_directive(
        0,
        care_nagging_count=2,
        user_high_distress=False,
        companion_country="JP",
        companion_region="Tokyo",
        local_hour=23,
    )
    assert "Mom-Mode Cooldown" in d_cool
    assert "ห้ามสั่งสอนหรือเตือนดูแลสุขภาพซ้ำ" in d_cool
    assert "ญี่ปุ่น" in d_cool
    assert "Tokyo" in d_cool
    assert "Anti-Mirroring" in d_cool
    assert "ถามมาได้เลย เดี๋ยวตอบให้" in d_cool
    assert "เรื่องเรียน เรื่องขนม หรือเรื่องอะไรก็ได้นะ" in d_cool
    assert "เราเพิ่งรู้ตัวว่าพูดผิดไป" in d_cool
    assert "ต่อรอง" in d_cool
    assert "ดึกมากแล้ว" in d_cool

    # High distress overrides Mom-Mode Cooldown
    d_distress = build_thai_rhythm_directive(
        0,
        care_nagging_count=2,
        user_high_distress=True,
        companion_country="JP",
    )
    assert "Mom-Mode Cooldown" not in d_distress


def test_agent_volatile_injects_mom_mode_cooldown_unless_high_distress(isolated_home: Path):
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "userLanguage": "th",
            "companionName": "Inoue Shiori",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
        },
        "persona": {"timezone": "Asia/Bangkok"},
    })
    ctx = isolated_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    (ctx / "soul" / "SOUL.md").write_text(load_thai_soul_template(), encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("นักศึกษาที่โตเกียว", encoding="utf-8")

    agent = Agent(
        provider=_RecordingProvider(),
        session_id="line:mom-cool",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )
    agent.messages.extend([
        {"role": "user", "content": "วันนี้ฝุ่นเยอะ"},
        {"role": "assistant", "content": "เปิดเครื่องฟอกกับใส่แมสก์ด้วยนะ อย่าฝืนล่ะ"},
        {"role": "user", "content": "โอเค เดี๋ยวนอนดึกหน่อย"},
    ])
    volatile = agent._build_volatile_context()
    assert "Mom-Mode Cooldown" in volatile
    assert "Anti-Mirroring" in volatile
    assert "ญี่ปุ่น" in volatile

    # High distress -> Mom-Mode Cooldown suppressed
    agent.messages.append({"role": "user", "content": "ไม่ไหวแล้ว เครียดมาก อยากร้องไห้"})
    volatile_distress = agent._build_volatile_context()
    assert "Mom-Mode Cooldown" not in volatile_distress


# ── 3. Onboard Thai persona.md Health-Nagging Removal ────────────────────────


def test_onboard_thai_persona_removes_constant_health_nagging(tmp_path: Path):
    choices = {
        "userName": "เปเปอร์",
        "userLanguage": "th",
        "userCountry": "TH",
        "companionName": "Inoue Shiori",
        "companionGender": "female",
        "companionCountry": "JP",
        "companionRegion": "Tokyo",
        "companionOccupation": "student",
        "archetype": "witty",
        "dynamic": "partners",
        "tone": "casual",
        "stress": "listen",
        "deepTalk": "everyday",
        "traits": ["playful"],
    }
    onboard._generate_persona_file(choices, str(tmp_path))
    persona = (tmp_path / "persona" / "persona.md").read_text(encoding="utf-8")
    assert "เตือนให้ดูแลตัวเอง กินข้าว ดื่มน้ำ พกร่ม" not in persona
    assert "ไม่ต้องคอยเตือนกินข้าว ดื่มน้ำ พกร่ม" in persona
    assert "ชีวิตประจำวัน" in persona
    assert "มุมมองเฉพาะตัว" in persona


# ── 4. Shortened Nickname Detection (TurnSidecar + CoupleCulture + Agent) ───


def test_turn_sidecar_and_couple_culture_nickname_first_time_reaction(isolated_home: Path):
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "userLanguage": "th",
            "companionName": "Inoue Shiori",
            "companionCountry": "JP",
        },
        "relationship": {"startMode": "getting_close"},
        "persona": {"timezone": "Asia/Bangkok"},
    })
    assert "companion_nickname" in TurnSidecar.SYSTEM_PROMPT
    assert "โอริ" in TurnSidecar.SYSTEM_PROMPT

    sidecar_json = json.dumps({
        "sentiment": "positive",
        "intensity": 0.5,
        "topic": "greeting",
        "summary": "User called companion โอริ",
        "couple_culture": {"companion_nickname": "โอริ"},
    }, ensure_ascii=False)
    parsed = TurnSidecar.parse(sidecar_json)
    assert parsed.couple_culture["companion_nickname"] == "โอริ"

    store = CoupleCultureStore()
    # Canonical name must not be stored as a new nickname
    ignored = store.apply_sidecar(
        TurnSidecar.parse(json.dumps({"couple_culture": {"companion_nickname": "Inoue Shiori"}})),
        companion_name="Inoue Shiori",
    )
    assert "companion_nickname" not in ignored

    # Shortened nickname "โอริ" is stored & triggers first-time reaction nudge
    now = datetime(2026, 12, 17, 20, 0, 0)
    applied = store.apply_sidecar(parsed, stage="getting_close", now=now, companion_name="Inoue Shiori")
    assert applied["companion_nickname"] == "โอริ"
    assert store.get_nicknames()["current_companion"] == "โอริ"
    assert store.pending_companion_nickname_reaction() == "โอริ"

    vol_first, _ = store.format_for_volatile(stage="getting_close", is_thai=True, now=now)
    assert "โอริ" in vol_first
    assert "ครั้งแรก" in vol_first
    assert "รีแอคเขินๆ หรือแซวขำๆ" in vol_first

    # Once acknowledged, subsequent volatile directives keep nickname without first-time nudge
    assert store.acknowledge_companion_nickname_reaction("โอริ") is True
    assert store.pending_companion_nickname_reaction() == ""
    vol_later, _ = store.format_for_volatile(stage="getting_close", is_thai=True, now=now)
    assert "โอริ" in vol_later
    assert "ครั้งแรก" not in vol_later


def test_agent_end_to_end_captures_nickname_and_nudges_once(isolated_home: Path):
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {
            "userLanguage": "th",
            "companionName": "Inoue Shiori",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
        },
        "relationship": {"startMode": "getting_close"},
        "persona": {"timezone": "Asia/Bangkok"},
    })
    ctx = isolated_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    (ctx / "soul" / "SOUL.md").write_text(load_thai_soul_template(), encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("ชื่อ Inoue Shiori", encoding="utf-8")

    sidecar_payload = json.dumps({
        "sentiment": "positive",
        "intensity": 0.4,
        "topic": "chat",
        "summary": "User called companion โอริ",
        "couple_culture": {"companion_nickname": "โอริ"},
    }, ensure_ascii=False)
    provider = _RecordingProvider(
        reply="หือ เรียกโอริเลยเหรอ 555 เขินนะเนี่ย",
        sidecar_json=sidecar_payload,
    )
    agent = Agent(
        provider=provider,
        session_id="line:nick-94",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )

    # Turn 1: user calls her "โอริ" -> sidecar saves it
    agent.chat("วันนี้ทำไรอยู่ โอริ")
    agent._bg_executor.shutdown(wait=True)

    assert any("Companion name: Inoue Shiori" in p for p in provider.seen_sidecar_user_prompts)
    assert agent.memory.couple_culture.get_nicknames()["current_companion"] == "โอริ"
    assert agent.memory.couple_culture.pending_companion_nickname_reaction() == "โอริ"

    # Turn 2: volatile prompt nudges first-time reaction, then _finalize_reply acknowledges it
    from concurrent.futures import ThreadPoolExecutor

    agent._bg_executor = ThreadPoolExecutor(max_workers=1)
    agent.chat("ชื่อนี้เรียกง่ายดีออก")
    agent._bg_executor.shutdown(wait=True)

    assert "รีแอคเขินๆ หรือแซวขำๆ" in provider.seen_system_prompts[-1]
    assert "โอริ" in provider.seen_system_prompts[-1]
    assert agent.memory.couple_culture.pending_companion_nickname_reaction() == ""

    # Turn 3: volatile prompt still knows nickname "โอริ" without repeating first-time nudge
    agent._bg_executor = ThreadPoolExecutor(max_workers=1)
    agent.chat("กินข้าวไปยัง")
    agent._bg_executor.shutdown(wait=True)

    assert "โอริ" in provider.seen_system_prompts[-1]
    assert "รีแอคเขินๆ หรือแซวขำๆ" not in provider.seen_system_prompts[-1]
