"""Phase 2 bug-hunt integration & regression tests for core contracts.

Covers SEAM-02, SEAM-03, BUG-006 through BUG-012, and Review Focus #1 & #2.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from herandhim import config
from herandhim.core import lang, timectx
from herandhim.core.agent import Agent
from herandhim.core.llm.base import LLMProvider
from herandhim.core.llm.openai_compatible import OpenAICompatibleProvider
from herandhim.core.llm.response import (
    MockChoice,
    MockFunction,
    MockMessage,
    MockResponse,
    MockToolCall,
)
from herandhim.core.llm.routing import RoutingProvider
from herandhim.core.memory.couple_culture import CoupleCultureStore, CoupleRitual
from herandhim.core.memory.milestones import MilestoneManager
from herandhim.core.turn_sidecar import TurnSidecar


def _msg_resp(text: str = "โอเคเลย", tool_calls=None) -> MockResponse:
    return MockResponse(
        choices=[MockChoice(message=MockMessage(content=text, tool_calls=tool_calls))]
    )


class DeterministicFakeProvider(LLMProvider):
    """Fake LLMProvider that separates main replies, safety calls, and sidecar calls."""

    def __init__(
        self,
        *,
        reply_text: str = "เข้าใจเลยนะ อยู่ตรงนี้เป็นเพื่อนเสมอนะ",
        stream_chunks: list[str] | None = None,
        sidecar_payloads: list[str] | None = None,
        sidecar_delay: float = 0.0,
        raise_on_chat: Exception | None = None,
    ) -> None:
        self.reply_text = reply_text
        self.stream_chunks = stream_chunks
        self.sidecar_payloads = list(sidecar_payloads or [])
        self.sidecar_delay = sidecar_delay
        self.raise_on_chat = raise_on_chat
        self.calls: list[dict] = []
        self.sidecar_calls: list[dict] = []
        self._lock = threading.Lock()

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        sys_txt = "\n".join(
            str(m.get("content", "")) for m in messages if m.get("role") == "system"
        )
        if "unified post-turn analysis sidecar" in sys_txt:
            if self.sidecar_delay > 0:
                time.sleep(self.sidecar_delay)
            with self._lock:
                self.sidecar_calls.append({"messages": messages, "ts": time.monotonic()})
                raw = self.sidecar_payloads.pop(0) if self.sidecar_payloads else "{}"
            return _msg_resp(raw)

        if "safety classifier" in sys_txt:
            return _msg_resp("NONE")

        with self._lock:
            self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if self.raise_on_chat is not None:
            raise self.raise_on_chat
        return _msg_resp(self.reply_text)

    def chat_stream(self, messages, tools=None, tool_choice="auto", **kwargs):
        if self.stream_chunks is None:
            return (yield from super().chat_stream(
                messages, tools=tools, tool_choice=tool_choice, **kwargs
            ))
        with self._lock:
            self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        full = ""
        for ch in self.stream_chunks:
            full += ch
            yield {"type": "text_delta", "text": ch}
        return _msg_resp(full)


@pytest.fixture
def isolated_home(monkeypatch, tmp_path) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERANDHIM_HOME", str(home))
    config.reset()
    return home


def _make_thai_agent(home: Path, provider: LLMProvider, *, start_mode: str = "getting_close") -> Agent:
    ctx = home / "context"
    (ctx / "soul").mkdir(parents=True, exist_ok=True)
    (ctx / "persona").mkdir(parents=True, exist_ok=True)
    (ctx / "profile").mkdir(parents=True, exist_ok=True)
    (ctx / "memory").mkdir(parents=True, exist_ok=True)
    (ctx / "skills").mkdir(parents=True, exist_ok=True)
    (ctx / "soul" / "SOUL.md").write_text("ชื่อ โคมิ พูดจาน่ารักอบอุ่น", encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("เป็นเพื่อนคุยที่ใส่ใจ", encoding="utf-8")
    (home / "herandhim.json").write_text(
        json.dumps(
            {
                "agent": {"language": "th"},
                "relationship": {"startMode": start_mode, "pacing": "balanced"},
                "persona": {"timezone": "Asia/Bangkok"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    config.load(force=True)
    return Agent(
        provider=provider,
        session_id="test:thai",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )


# ── BUG-006: TurnSidecar malformed JSON & string booleans ─────────────────────


def test_turn_sidecar_malformed_json_types_and_string_booleans():
    """BUG-006: String 'false', NaN/Inf, [] vs {}, and bad ritual hours must sanitize safely."""
    raw = json.dumps(
        {
            "sentiment": None,
            "intensity": "nan",
            "topic": None,
            "summary": None,
            "follow_up": "false",
            "companion_facts": {"not": "a list"},
            "distress_target": None,
            "conflict_signal": "false",
            "conflict_reason": None,
            "conflict_severity": "2.0",
            "repair_signal": "no",
            "companion_emotion": "INVALID_EMO",
            "confession_signal": "0",
            "user_advice_given": "false",
            "current_read": ["not", "a", "dict"],
            "attunement_observations": [
                {
                    "category": "tone",
                    "key": "short_replies",
                    "description": "prefers brief lines",
                    "evidence_quote": "ok",
                    "contradicts": "false",
                }
            ],
            "narrative_arc": [],
            "crystallization_candidate": {
                "moment": "Should not pass with NaN",
                "why_it_matters": "nan resonance must become 0.0",
                "resonance": "nan",
            },
            "micro_followup": {
                "kind": "appointment",
                "label": "หาหมอฟันพรุ่งนี้",
                "check_in_hours": "inf",
                "note": None,
            },
            "couple_culture": {
                "inside_joke": ["wrong-type"],
                "ritual": {
                    "name": "Morning tea",
                    "days_of_week": "fri",
                    "hour": "evening",
                    "prompt_hint": "Share morning tea",
                },
            },
        }
    )

    parsed = TurnSidecar.parse(f"```json\n{raw}\n```")
    assert parsed.sentiment == "neutral"
    assert parsed.intensity == 0.0
    assert parsed.follow_up is False
    assert parsed.conflict_signal is False
    assert parsed.conflict_severity == 2
    assert parsed.repair_signal is False
    assert parsed.confession_signal is False
    assert parsed.user_advice_given is False
    assert parsed.companion_emotion == ""
    assert parsed.current_read == {}
    assert parsed.narrative_arc == {}
    assert parsed.crystallization_candidate == {}
    assert parsed.attunement_observations[0]["contradicts"] is False
    assert parsed.micro_followup["check_in_hours"] == 12.0
    assert parsed.couple_culture["ritual"]["hour"] == 21


def test_couple_culture_malformed_ritual_hour_does_not_crash(isolated_home):
    """BUG-006: CoupleRitual.from_dict and apply_sidecar handle non-numeric ritual hour."""
    rit = CoupleRitual.from_dict(
        {
            "name": "Night check-in",
            "prompt_hint": "Say goodnight",
            "hour": "evening",
            "window_minutes": "bad",
        }
    )
    assert rit is not None
    assert rit.hour == 21
    assert rit.window_minutes == 90

    store = CoupleCultureStore(str(isolated_home / "rel"))

    class FakeParsed:
        couple_culture = {
            "ritual": {
                "name": "Tea time",
                "prompt_hint": "Ask about tea",
                "hour": "afternoon",
                "days_of_week": "mon",
            }
        }

    res = store.apply_sidecar(FakeParsed(), stage="dating")
    assert "ritual" in res


# ── BUG-007 / SEAM-02: Background thread safety, contextvars & Windows atomic ─


def test_bg_affect_preserves_contextvars_and_serializes_concurrent_turns(
    isolated_home, monkeypatch
):
    """BUG-007: _do_affect_analysis propagates contextvars and avoids rapid-turn races."""
    observed_tzs: list[str | None] = []
    orig_apply = None

    # Turn 1 is slow and external-distress (sets _last_user_high_distress=True);
    # Turn 2 is fast and positive (sets _last_user_high_distress=False).
    # Without serialization, Turn 1 finishes AFTER Turn 2 and clobbers _last_user_high_distress!
    p1 = json.dumps(
        {
            "sentiment": "negative",
            "intensity": 0.85,
            "topic": "work",
            "summary": "stressed at work",
            "distress_target": "external",
            "micro_followup": {
                "kind": "appointment",
                "label": "Dentist checkup",
                "check_in_hours": 10,
                "note": "at 10am",
            },
            "attunement_observations": [
                {
                    "category": "tone",
                    "key": "hallucinated",
                    "description": "made up quote",
                    "evidence_quote": "this quote is NOT in user input",
                },
                {
                    "category": "tone",
                    "key": "work_vent",
                    "description": "vents about work",
                    "evidence_quote": "งานหนักมาก",
                },
            ],
            "narrative_arc": {
                "action": "open",
                "owner": "user",
                "title": "Big work deadline",
                "note": "stressed this week",
            },
        }
    )
    p2 = json.dumps(
        {
            "sentiment": "positive",
            "intensity": 0.7,
            "topic": "relief",
            "summary": "feeling better now",
            "distress_target": "none",
            "micro_followup": {
                "kind": "craving",
                "label": "Mango sticky rice",
                "check_in_hours": 6,
                "note": "dinner treat",
            },
        }
    )

    class StaggeredSidecarProvider(DeterministicFakeProvider):
        def __init__(self) -> None:
            super().__init__(sidecar_payloads=[p1, p2])
            self._idx = 0

        def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
            sys_txt = "\n".join(
                str(m.get("content", "")) for m in messages if m.get("role") == "system"
            )
            if "unified post-turn analysis sidecar" in sys_txt:
                observed_tzs.append(timectx.user_timezone())
                with self._lock:
                    my_idx = self._idx
                    self._idx += 1
                    raw = self.sidecar_payloads.pop(0)
                if my_idx == 0:
                    time.sleep(0.15)
                return _msg_resp(raw)
            return super().chat(messages, tools=tools, tool_choice=tool_choice, **kwargs)

    provider = StaggeredSidecarProvider()
    agent = _make_thai_agent(isolated_home, provider)

    orig_apply = agent.memory.attunement.apply_sidecar

    def spy_apply(parsed, user_input, **kwargs):
        observed_tzs.append(timectx.user_timezone())
        return orig_apply(parsed, user_input, **kwargs)

    monkeypatch.setattr(agent.memory.attunement, "apply_sidecar", spy_apply)

    tok = timectx.set_current_timezone("America/New_York")
    try:
        agent.chat("งานหนักมาก เครียดสุดๆ เลย")
        agent.chat("ดีขึ้นแล้ว ขอบคุณนะ")
    finally:
        timectx._current_timezone.reset(tok)

    agent._bg_executor.shutdown(wait=True)

    # Contextvar propagated into background threads
    assert observed_tzs
    assert all(tz == "America/New_York" for tz in observed_tzs)

    # Turn 1 must NOT overwrite Turn 2's _last_user_high_distress
    assert agent._last_user_high_distress is False

    # Hallucinated quote rejected, verbatim quote accepted
    patterns = agent.memory.attunement.get_patterns()
    keys = {p.key for p in patterns}
    assert "work_vent" in keys
    assert "hallucinated" not in keys

    # Sibling sidecar outputs persisted without race drops
    from herandhim.core.personal_dates import PersonalDates

    assert any(d.label == "Dentist checkup" for d in PersonalDates().all())
    assert any(w.text == "Mango sticky rice" for w in agent._wishlist.list_pending())
    assert any(a.title == "Big work deadline" for a in agent.memory.narrative_arcs.list_open())


def test_atomic_write_json_retries_transient_permission_error(isolated_home, monkeypatch):
    """BUG-007: Windows PermissionError on os.replace must retry and succeed."""
    from herandhim.core import jsonl_utils

    target = isolated_home / "test_retry.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError(5, "Access is denied", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(jsonl_utils.os, "replace", flaky_replace)
    ok = jsonl_utils.atomic_write_json(target, {"ok": True, "lang": "ภาษาไทย"})
    assert ok is True
    assert attempts["n"] == 2
    assert json.loads(target.read_text(encoding="utf-8"))["lang"] == "ภาษาไทย"


# ── BUG-008: MilestoneManager.get_relationship_age_str return type ────────────


def test_milestone_relationship_age_str_returns_str_on_anniversary(isolated_home):
    """BUG-008: get_relationship_age_str() must always return str, never a (True, ...) tuple."""
    mm = MilestoneManager(str(isolated_home / "rel"))
    thirty_days_ago = (date.today() - timedelta(days=30)).isoformat()
    mm.ensure_first_chat_date(force_date=thirty_days_ago)
    mm.set_dating_anniversary(anniversary_date=thirty_days_ago)

    age_str = mm.get_relationship_age_str()
    assert isinstance(age_str, str)
    assert "(" not in age_str


# ── BUG-009: Pending volatile ack flags on budget drop & LLM failure ──────────


def test_volatile_pending_flags_not_marked_when_budget_drops_or_chat_fails(
    isolated_home, monkeypatch
):
    """BUG-009: Budget-dropped volatile items or failed LLM turns must NOT mark acks delivered."""
    provider = DeterministicFakeProvider(reply_text="รับทราบค่า")
    agent = _make_thai_agent(isolated_home, provider, start_mode="dating")

    # Seed pending reflex diary, addressable attunement, closed arc, and inside joke
    agent.memory.reflex.evaluate_reflexes(
        {"warmth": 0.9, "happy": 0.8},
        stage="dating",
        is_thai=True,
    )
    assert agent.memory.reflex.peek_pending_diary() is not None

    for i in range(3):
        agent.memory.attunement.record_observation(
            "tone", "likes_warmth", "likes warm tone", "ชอบคุยอบอุ่น", "ชอบคุยอบอุ่นมาก"
        )
    assert len(agent.memory.attunement.get_addressable_patterns()) == 1

    arc = agent.memory.narrative_arcs.open_arc("Exam prep", owner="user", stage_note="studying")
    agent.memory.narrative_arcs.close_arc(arc.id, outcome="Passed!")

    agent.memory.couple_culture.add_inside_joke("ชาบูเที่ยงคืน", context="late dinner")

    # 1) Force tight volatile budget so Priority 2 blocks are dropped
    monkeypatch.setattr(
        config,
        "get_int",
        lambda *keys, **kw: 200 if keys == ("agent", "volatileMaxChars") else kw.get("default", 0),
    )
    out = agent.chat("สวัสดี")
    agent._bg_executor.shutdown(wait=True)
    assert out == "รับทราบค่า"

    # Nothing should have been marked delivered because Priority 2 blocks were dropped!
    assert agent.memory.reflex.peek_pending_diary() is not None
    assert len(agent.memory.attunement.get_addressable_patterns()) == 1
    assert len(agent.memory.narrative_arcs.list_recently_closed(uncelebrated_only=True)) == 1

    # 2) Restore normal budget, make LLM raise an error -> pending flags must clear & not mark delivered
    monkeypatch.undo()
    monkeypatch.setenv("HERANDHIM_HOME", str(isolated_home))
    config.reset()
    config.load(force=True)

    provider.raise_on_chat = RuntimeError("upstream 503")
    err_out = agent.chat("เป็นไงบ้าง")
    assert err_out.startswith("Error:")
    assert agent._pending_diary_ts is None
    assert agent._pending_attunement_ids == []
    assert agent._pending_celebrated_arc_ids == []
    assert agent._pending_joke_ids == []
    assert agent.memory.reflex.peek_pending_diary() is not None
    assert len(agent.memory.attunement.get_addressable_patterns()) == 1
    assert len(agent.memory.narrative_arcs.list_recently_closed(uncelebrated_only=True)) == 1


# ── BUG-010 / SEAM-03: CLI onboard & lang fallback ────────────────────────────


def test_onboard_save_config_persists_agent_language_and_lang_fallback(isolated_home):
    """BUG-010: CLI onboard must persist agent.language and lang.chat_lang() falls back safely."""
    from herandhim import onboard

    cfg = {
        "companion": {
            "userLanguage": "th",
            "companionCountry": "TH",
            "companionRegion": "Bangkok",
            "userCountry": "TH",
            "relationshipStartMode": "just_met",
            "relationshipPacing": "balanced",
        },
        "llm": {"provider": "deepseek", "deepseek": {"apiKey": "sk-test"}},
    }
    out_path = onboard._save_config(cfg, None)
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert saved["agent"]["language"] == "th"
    assert saved["persona"]["timezone"] == "Asia/Bangkok"
    assert lang.is_thai() is True

    # Fallback when legacy config only has companion.userLanguage
    (isolated_home / "herandhim.json").write_text(
        json.dumps({"companion": {"userLanguage": "th-TH"}}),
        encoding="utf-8",
    )
    config.load(force=True)
    assert lang.chat_lang() == "th-th"
    assert lang.is_thai() is True


# ── BUG-011 / SEAM-03: chat() vs chat_stream() parity & Thai slop ─────────────


def test_chat_stream_sanitizes_thai_slop_before_on_token_and_matches_tool_limit(
    isolated_home,
):
    """BUG-011: chat_stream must clean Thai AI slop before emitting tokens and handle MAX_TOOL_ROUNDS safely."""
    chunks = [
        "เข้าใจเลยนะ — เหนื่อยมั้ย\n",
        "ฉันอยู่ตรงนี้เพื่อคุณเสมอ\n",
        "พักผ่อนเยอะๆ นะ ดื่มน้ำอุ่นเยอะๆ นะ!",
    ]
    provider = DeterministicFakeProvider(stream_chunks=chunks)
    agent = _make_thai_agent(isolated_home, provider)

    emitted: list[str] = []
    final_text = agent.chat_stream("วันนี้เหนื่อยจัง", on_token=emitted.append)
    agent._bg_executor.shutdown(wait=True)

    joined_stream = "".join(emitted)
    assert "—" not in joined_stream
    assert "ฉันอยู่ตรงนี้เพื่อคุณเสมอ" not in joined_stream
    assert "ดื่มน้ำอุ่น" not in joined_stream
    assert "—" not in final_text
    assert "ฉันอยู่ตรงนี้เพื่อคุณเสมอ" not in final_text
    assert "ดื่มน้ำอุ่น" not in final_text
    assert joined_stream == final_text


def test_chat_stream_tool_round_limit_parity_handles_errors_and_streams_final(isolated_home):
    """BUG-011: chat_stream MAX_TOOL_ROUNDS must catch errors like chat() and emit forced reply."""

    class LoopingToolProvider(LLMProvider):
        def __init__(self, fail_final: bool) -> None:
            self.fail_final = fail_final
            self.n = 0

        def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
            sys_txt = "\n".join(
                str(m.get("content", "")) for m in messages if m.get("role") == "system"
            )
            if "unified post-turn analysis sidecar" in sys_txt:
                return _msg_resp("{}")
            if tool_choice == "none":
                if self.fail_final:
                    raise RuntimeError("final error")
                return _msg_resp("สรุปให้แล้วนะ")
            self.n += 1
            return _msg_resp(
                "",
                tool_calls=[
                    MockToolCall(
                        id=f"tc_{self.n}",
                        function=MockFunction(name="memory_list_files", arguments="{}"),
                    )
                ],
            )

    # 1) Failing final forced call returns Error string instead of raising
    agent_err = _make_thai_agent(isolated_home, LoopingToolProvider(fail_final=True))
    agent_err.MAX_TOOL_ROUNDS = 1
    res_err = agent_err.chat_stream("test")
    assert res_err.startswith("Error (after hitting tool limit):")

    # 2) Successful forced final call streams to on_token
    agent_ok = _make_thai_agent(isolated_home, LoopingToolProvider(fail_final=False))
    agent_ok.MAX_TOOL_ROUNDS = 1
    streamed: list[str] = []
    res_ok = agent_ok.chat_stream("test", on_token=streamed.append)
    agent_ok._bg_executor.shutdown(wait=True)
    assert res_ok == "สรุปให้แล้วนะ"
    assert "สรุปให้แล้วนะ" in "".join(streamed)


# ── BUG-012 & Rule 2 / Rule 4 integration contracts ──────────────────────────


def test_openai_compatible_strips_volatile_prefix_and_routing_returns_to_primary():
    """BUG-012 + Rule 2: OpenAICompatibleProvider strips [[VOLATILE]] and RoutingProvider returns to primary."""
    oai = OpenAICompatibleProvider(
        api_key="sk-test",
        base_url="https://api.example.com/v1",
        model_name="deepseek-chat",
    )
    captured = {}

    def fake_create(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _msg_resp("ok")

    oai.client = MagicMock()
    oai.client.chat.completions.create = fake_create

    msgs = [
        {"role": "system", "content": "Static prompt"},
        {"role": "system", "content": "[[VOLATILE]]Current time: 12:00"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "ดูรูปนี้หน่อย"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        },
        {"role": "assistant", "content": "น่ารักจัง"},
        {"role": "user", "content": "แล้ววันนี้กินไรดี"},
    ]
    vision = MagicMock(spec=LLMProvider)
    vision.model_name = "gemini-vision"
    rp = RoutingProvider(primary=oai, vision=vision)

    rp.chat(msgs)
    vision.chat.assert_not_called()
    sent_sys = [m["content"] for m in captured["messages"] if m["role"] == "system"]
    assert all("[[VOLATILE]]" not in c for c in sent_sys)
    assert any("Current time: 12:00" in c for c in sent_sys)
    # Historical image was collapsed
    assert "[รูปภาพที่ส่งก่อนหน้า]" in captured["messages"][2]["content"]


def test_priority_override_hierarchy_and_external_distress_trust(isolated_home):
    """Rule 4: Crisis > First-Meet > High Distress > Conflict Repair > Busy + external trust gain."""
    provider = DeterministicFakeProvider(
        sidecar_payloads=[
            json.dumps(
                {
                    "sentiment": "negative",
                    "intensity": 0.8,
                    "topic": "work",
                    "summary": "bad day at work",
                    "distress_target": "external",
                    "conflict_signal": False,
                    "confession_signal": True,  # day-1 confession MUST be gated out in just_met
                }
            )
        ]
    )
    agent = _make_thai_agent(isolated_home, provider, start_mode="just_met")

    # 1) First-meet turn with external distress boosts trust/intimacy and rejects day-1 dating
    trust_before = agent.memory.relationship.get_all()["trust"]
    agent.chat("งานหนักมากเลย เป็นแฟนกันนะ")
    agent._bg_executor.shutdown(wait=True)
    rel = agent.memory.relationship.get_all()
    assert rel["trust"] > trust_before
    assert agent.memory.relationship.get_stage() == "just_met"

    # 2) In getting_close/dating: Active Conflict overrides Busy Mode; High Distress suppresses Conflict
    agent_rel = _make_thai_agent(isolated_home, provider, start_mode="dating")
    agent_rel.memory.relationship.reset_for_start_mode("dating")
    from herandhim.core import life_sim
    from herandhim.core.life_sim import ScheduleSlot, StructuredDailyPlan

    plan = StructuredDailyPlan(
        date=timectx.now_in_bot_tz().date().isoformat(),
        slots=[
            ScheduleSlot(start="00:00", end="23:59", activity="ทำงาน", availability="busy"),
        ],
    )
    life_sim.save_structured_plan(plan)

    agent_rel.memory.conflict.trigger_rupture(
        topic="late_reply",
        reason="หายไปนาน",
        severity=1,
        stage="dating",
        intensity=0.7,
    )
    agent_rel.chat("ขอโทษนะ เมื่อกี้ติดงาน")
    agent_rel._bg_executor.shutdown(wait=True)
    assert agent_rel._last_busy_mode_active is False

    # High Distress suppresses conflict directive AND Busy Mode
    agent_rel._last_user_high_distress = True
    volatile = agent_rel._build_volatile_context()
    assert "💛 ผู้ใช้กำลังเครียด" in volatile
    assert "🌧 สถานะความสัมพันธ์ตอนนี้" not in volatile
    assert "🩹 สถานะความสัมพันธ์ตอนนี้" not in volatile
    assert agent_rel._last_busy_mode_active is False

    # 3) Crisis Safety preempts LLM and returns Thai helpline 1323
    calls_before = len(provider.calls)
    crisis_reply = agent.chat("ไม่อยากอยู่แล้ว อยากตาย")
    assert len(provider.calls) == calls_before  # LLM was NOT called
    assert "1323" in crisis_reply or "findahelpline.com" in crisis_reply
