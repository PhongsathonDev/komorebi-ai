"""Unit & integration tests for Phase 6 (Life Simulation & Smart Proactive Engine, 6.1 - 6.3)."""

from __future__ import annotations

import asyncio
import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from herandhim import config
from herandhim.channels.line_bot import LineBot, LinePushQuota
from herandhim.core import humanize, life_sim, proactive_state
from herandhim.core.agent import Agent
from herandhim.core.image_gen import scene_builder
from herandhim.core.life_world import MiniArcStore, SideCastStore
from herandhim.core.persistent_agent import PersistentAgent
from herandhim.core.proactive_state import UserPresenceStore
from herandhim.core.session_store import SessionStore
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.scheduler import planner
from herandhim.scheduler.proactive import (
    ProactiveCandidate,
    ProactiveMessenger,
    evaluate_hard_gates,
    load_proactive_drafts,
    select_best_candidate_d_reflection,
)
from herandhim.session_manager import SessionManager
from herandhim.web.app import create_app


def _mock_provider(reply_text: str = "อือ เข้าใจแล้วนะ"):
    p = MagicMock()
    p.model_name = "mock-model"
    p.supports_images = False
    p.chat.return_value = MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=reply_text,
                    tool_calls=None,
                    model_dump=lambda: {"role": "assistant", "content": reply_text},
                )
            )
        ]
    )
    return p


class _TempHomeMixin:
    def _init_temp_home(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()
        with proactive_state._lock:
            proactive_state._unanswered.clear()

    def _cleanup_temp_home(self) -> None:
        from herandhim.core.storage import StorageManager
        from herandhim.web import app as web_app

        web_app._reset_agent()
        StorageManager.reset_for_tests()
        with proactive_state._lock:
            proactive_state._unanswered.clear()
        config.reset()
        config._HERANDHIM_BASE = self._prev_base
        try:
            self._tmp.cleanup()
        except OSError:
            pass

    def _write_cfg(self, data: dict) -> None:
        cfg_path = self.root / "herandhim.json"
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        config.load(str(cfg_path), force=True)


# ── 6.1 Structured 24h Life Simulation, Busy Mode & Naturalness ──────────────


class TestLifeSimAndNaturalness61(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_parse_save_and_query_structured_plan_with_midnight_wrap(self) -> None:
        raw_json = """```json
        {
          "mood": "วันนี้อารมณ์ดีมาก",
          "slots": [
            {"start": "08:00", "end": "09:00", "activity": "กินกาแฟร้านประจำ", "location": "Baanbrew", "availability": "free"},
            {"start": "09:00", "end": "12:00", "activity": "ประชุมลูกค้า", "location": "ออฟฟิศ", "availability": "busy"},
            {"start": "12:00", "end": "13:00", "activity": "นั่ง BTS ไปหาลูกค้า", "location": "BTS อโศก", "availability": "commuting"},
            {"start": "13:00", "end": "18:00", "activity": "พักเบรกว่างคุย", "location": "คาเฟ่", "availability": "free"},
            {"start": "23:30", "end": "07:00", "activity": "นอนหลับพักผ่อน", "location": "ห้องนอน", "availability": "sleeping"}
          ]
        }
        ```"""
        plan = life_sim.parse_llm_plan_output(raw_json, date_str="2026-12-16", weather="28°C", holiday="Regular day")
        self.assertEqual(len(plan.slots), 5)
        self.assertEqual(plan.slots[1].availability, "busy")

        jp, mp = life_sim.save_structured_plan(plan, lang="th")
        self.assertTrue(jp.is_file())
        self.assertTrue(mp.is_file())
        self.assertFalse(planner.plan_is_stale())

        busy_status = life_sim.get_current_activity(datetime(2026, 12, 16, 10, 30))
        self.assertTrue(busy_status["has_plan"])
        self.assertEqual(busy_status["availability"], "busy")
        self.assertEqual(busy_status["location"], "ออฟฟิศ")
        self.assertEqual(busy_status["next_free_time"], "13:00")

        # Midnight wrap: 01:15 still falls inside 23:30 -> 07:00 sleeping slot
        sleep_status = life_sim.get_current_activity(datetime(2026, 12, 17, 1, 15))
        self.assertEqual(sleep_status["availability"], "sleeping")

        # Scene builder consumes structured plan when today_plan.json exists
        scene = scene_builder.build_scene(datetime(2026, 12, 16, 10, 30))
        self.assertIn("ประชุมลูกค้า", scene.activity)
        self.assertIn("ออฟฟิศ", scene.activity)

    def test_markdown_fallback_parsing(self) -> None:
        md = "- 08:30 ตื่นนอนชงกาแฟ\n- 10:00 ประชุมทีมด่วน\n- 23:45 เข้านอนหลับแล้ว"
        plan = life_sim.parse_llm_plan_output(md, date_str="2026-12-16")
        self.assertEqual(len(plan.slots), 3)
        self.assertEqual(plan.slots[1].availability, "busy")
        self.assertEqual(plan.slots[2].availability, "sleeping")

    def test_priority_override_for_busy_mode(self) -> None:
        self.assertTrue(life_sim.should_apply_busy_mode("busy", enabled=True))
        self.assertTrue(life_sim.should_apply_busy_mode("sleeping", enabled=True))
        self.assertFalse(life_sim.should_apply_busy_mode("free", enabled=True))
        self.assertFalse(life_sim.should_apply_busy_mode("busy", enabled=False))
        self.assertFalse(life_sim.should_apply_busy_mode("busy", enabled=True, crisis_active=True))
        self.assertFalse(life_sim.should_apply_busy_mode("busy", enabled=True, first_meet_active=True))
        self.assertFalse(life_sim.should_apply_busy_mode("busy", enabled=True, user_high_distress=True))
        self.assertFalse(life_sim.should_apply_busy_mode("busy", enabled=True, conflict_active=True))

    def test_humanize_busy_delay_typo_correction_and_line_sticker(self) -> None:
        d_free = humanize.reply_delay("ok", pace_multiplier=1.0, availability="free")
        d_sleep = humanize.reply_delay("ok", pace_multiplier=1.0, availability="sleeping")
        self.assertGreater(d_sleep, d_free)

        rng = random.Random(42)
        bubbles = humanize.maybe_add_typo_correction(
            ["วันนี้คิดถึงเธอนะ"],
            probability=1.0,
            enabled=True,
            is_thai=True,
            rng=rng,
        )
        self.assertEqual(len(bubbles), 2)
        self.assertIn("คิดถงึ", bubbles[0])
        self.assertEqual(bubbles[1], "*คิดถึง*")

        # Skip URLs & disabled
        self.assertEqual(
            humanize.maybe_add_typo_correction(["https://example.com คิดถึง"], probability=1.0, is_thai=True),
            ["https://example.com คิดถึง"],
        )
        self.assertEqual(
            humanize.maybe_add_typo_correction(["วันนี้คิดถึงเธอนะ"], probability=1.0, enabled=False, is_thai=True),
            ["วันนี้คิดถึงเธอนะ"],
        )

        stk = humanize.pick_line_sticker("คิดถึงนะ", probability=1.0, enabled=True, rng=rng)
        self.assertIsNotNone(stk)
        self.assertEqual(stk["type"], "sticker")
        self.assertTrue(stk["packageId"])
        self.assertTrue(stk["stickerId"])

    def test_planner_generates_thai_structured_plan_with_side_cast_and_arcs(self) -> None:
        self._write_cfg({"agent": {"language": "th"}})
        payload = json.dumps({
            "mood": "ชิลๆ",
            "slots": [
                {"start": "08:00", "end": "09:00", "activity": "แวะร้าน Baanbrew กับเมย์", "location": "Baanbrew", "availability": "free"},
                {"start": "09:00", "end": "17:00", "activity": "ทำงานกับพี่ต้น", "location": "ออฟฟิศ", "availability": "busy"},
            ],
        }, ensure_ascii=False)
        prov = _mock_provider(payload)
        with patch("herandhim.scheduler.planner._fetch_weather_brief", return_value="อากาศแจ่มใส 29°C"):
            asyncio.run(planner.generate_daily_plan(prov))

        self.assertTrue(life_sim.plan_json_path().is_file())
        self.assertTrue(life_sim.plan_md_path().is_file())
        prompt_sent = prov.chat.call_args[0][0][0]["content"]
        self.assertIn("เมย์", prompt_sent)
        self.assertTrue(MiniArcStore().list_open(owner="companion"))

    def test_planner_enforces_pre_dating_stage_and_marks_partner_plan_stale(self) -> None:
        from herandhim.core.memory.emotional_graph import RelationshipStore

        self._write_cfg({"agent": {"language": "th"}, "relationship": {"startMode": "just_met"}})
        RelationshipStore(str(self.root / "context" / "affect"), start_mode="just_met").reset_for_start_mode("just_met")

        payload = json.dumps({
            "mood": "ชิลๆ",
            "slots": [
                {"start": "00:00", "end": "23:59", "activity": "อ่านหนังสือและจิบชาเขียว", "availability": "free"},
            ],
        }, ensure_ascii=False)
        prov = _mock_provider(payload)
        with patch("herandhim.scheduler.planner._fetch_weather_brief", return_value="อากาศแจ่มใส 29°C"):
            asyncio.run(planner.generate_daily_plan(prov))

        prompt_sent = prov.chat.call_args[0][0][0]["content"]
        self.assertIn("ยังไม่ได้เป็นแฟนกัน", prompt_sent)
        saved = json.loads(life_sim.plan_json_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["relationship_stage"], "just_met")
        self.assertFalse(planner.plan_is_stale())

        # A legacy/contaminated plan mentioning "คุณแฟน" while still just_met must be marked stale
        bad_plan = life_sim.parse_llm_plan_output(
            json.dumps({
                "slots": [
                    {"start": "00:00", "end": "23:59", "activity": "นอนเล่นโทรศัพท์และอ้อนคุณแฟนก่อนนอน", "availability": "free"},
                ],
            }, ensure_ascii=False),
            date_str=datetime.now().date().isoformat(),
        )
        life_sim.save_structured_plan(bad_plan, lang="th")
        self.assertTrue(planner.plan_is_stale())

        # Once confirmed dating, the same plan is valid and not treated as stale
        RelationshipStore(str(self.root / "context" / "affect")).confirm_dating()
        self.assertFalse(planner.plan_is_stale())

    def test_line_bot_busy_mode_queues_delayed_callback(self) -> None:
        self._write_cfg({"channels": {"line": {"channelSecret": "sec", "channelAccessToken": "tok"}}})
        sm = SessionManager(
            store=SessionStore(str(self.root / "sessions")),
            agent_factory=lambda sid: MagicMock(),
        )
        bot = LineBot(
            channel_secret="sec",
            channel_access_token="tok",
            session_manager=sm,
            quota=LinePushQuota(path=self.root / "quota.json", monthly_cap=100),
        )
        bot.reply_messages = AsyncMock(return_value=True)
        bot.push_messages = AsyncMock(return_value=True)
        bot.show_loading_animation = AsyncMock()

        fake_agent = MagicMock()
        fake_agent.soul_instruction = "soul"
        fake_agent.persona_instruction = "persona"
        fake_agent._last_influence_hints = SimpleNamespace(typing_pace_multiplier=1.0)
        fake_agent._last_life_status = {"availability": "busy", "next_free_time": "18:00"}
        fake_agent._last_busy_mode_active = True
        fake_agent._last_user_high_distress = False
        fake_agent.consume_attachments.return_value = []
        fake_agent.chat.return_value = "ตอนนี้ติดประชุมอยู่ เดี๋ยวทักกลับนะ"
        sm.get_or_create = MagicMock(return_value=fake_agent)

        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            asyncio.run(
                bot._process_turn(
                    target_id="U123",
                    user_id="U123",
                    source_type="user",
                    reply_token="rtok",
                    user_text="เย็นนี้กินอะไรดี",
                    image_parts=[],
                    has_voice=False,
                )
            )

        bot.reply_messages.assert_awaited_once()
        bot.push_messages.assert_not_awaited()
        raw_cbs = json.loads(life_sim.callbacks_path().read_text(encoding="utf-8"))
        self.assertEqual(len(raw_cbs), 1)
        self.assertEqual(raw_cbs[0]["session_id"], "line:U123")
        self.assertIn("เย็นนี้กินอะไรดี", raw_cbs[0]["topic_summary"])

    def test_web_status_and_config_validation_for_phase6(self) -> None:
        self._write_cfg({"llm": {"provider": "deepseek", "deepseek": {"apiKey": "sk-test"}}})
        plan = life_sim.parse_llm_plan_output(
            json.dumps({"slots": [{"start": "00:00", "end": "23:59", "activity": "working on project", "availability": "busy"}]}),
            date_str=datetime.now().date().isoformat(),
        )
        life_sim.save_structured_plan(plan)

        app = create_app(provider=_mock_provider())
        client = TestClient(app)

        st = client.get("/api/status").json()
        self.assertIn("lifeStatus", st)
        self.assertEqual(st["lifeStatus"]["availability"], "busy")

        sanctum = client.get("/api/sanctum/status").json()
        self.assertIn("lifeStatus", sanctum)

        bad = client.post("/api/config", json={"patch": {"life": {"busyMode": "yes"}}})
        self.assertEqual(bad.status_code, 400)

        good = client.post(
            "/api/config",
            json={"patch": {"life": {"busyMode": False, "humanImperfection": False}, "proactive": {"dReflection": False}}},
        )
        self.assertEqual(good.status_code, 200)
        self.assertFalse(config.busy_mode_enabled())
        self.assertFalse(config.human_imperfection_enabled())
        self.assertFalse(config.proactive_d_reflection())


# ── 6.2 Persistent Side-Cast & Personal Mini-Arcs ────────────────────────────


class TestLifeWorld62(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_side_cast_persistence_and_language_seeding(self) -> None:
        store = SideCastStore()
        seeded = store.load(lang="th")
        self.assertGreaterEqual(len(seeded["characters"]), 2)
        first_name = seeded["characters"][0]["name"]

        # Reloading with another lang does NOT overwrite existing side_cast.json
        reloaded = SideCastStore().load(lang="en")
        self.assertEqual(reloaded["characters"][0]["name"], first_name)

        store.upsert_character("บอสเอก", "boss", "ชอบนัดประชุมเช้า")
        self.assertIn("บอสเอก", store.format_for_planner("th"))

    def test_mini_arc_lifecycle_and_cap(self) -> None:
        store = MiniArcStore()
        a1 = store.create_arc("ฝึกทำทาร์ตไข่", stage_note="กำลังลองสูตรแป้ง", needs_user_advice=True)
        a2 = store.create_arc("ปั่นพอร์ตส่งลูกค้า", stage_note="เหลือแก้สี")
        store.create_arc("ปลูกมอนสเตอร่า", stage_note="เพิ่งเปลี่ยนกระถาง")
        # 4th open arc closes the oldest to keep max 3 open
        a4 = store.create_arc("ซ้อมวิ่ง 5km", stage_note="วันแรก")
        open_ids = {a.id for a in store.list_open()}
        self.assertEqual(len(open_ids), 3)
        self.assertNotIn(a1.id, open_ids)
        self.assertIn(a4.id, open_ids)

        # Daily progress increments once per day
        store.increment_daily_progress("2026-12-16")
        store.increment_daily_progress("2026-12-16")
        refreshed = [a for a in store.list_open() if a.id == a2.id][0]
        self.assertEqual(refreshed.day_count, 2)
        self.assertTrue(refreshed.needs_user_advice)

        # Advice + resolution
        store.record_user_advice(a2.id, "ลองปรับเป็นโทนอุ่นดู")
        after_advice = [a for a in store.list_open() if a.id == a2.id][0]
        self.assertEqual(after_advice.user_advice, "ลองปรับเป็นโทนอุ่นดู")
        self.assertFalse(after_advice.needs_user_advice)

        cands = store.get_proactive_candidates()
        self.assertTrue(any(c["id"] == f"mini_arc_update:{a2.id}" for c in cands))

        store.resolve_arc(a2.id, "ลูกค้าอนุมัติผ่านรอบแรกเลย")
        self.assertNotIn(a2.id, {a.id for a in store.list_open()})

    def test_sidecar_and_agent_wiring_for_phase6(self) -> None:
        self._write_cfg({"agent": {"language": "th"}, "life": {"busyMode": True}})
        plan = life_sim.parse_llm_plan_output(
            json.dumps({
                "slots": [
                    {"start": "00:00", "end": "23:59", "activity": "ปั่นงานดีไซน์", "location": "สตูดิโอ", "availability": "busy"}
                ]
            }),
            date_str=datetime.now().date().isoformat(),
        )
        life_sim.save_structured_plan(plan, lang="th")
        SideCastStore().seed_defaults("th")
        arc = MiniArcStore().create_arc("ทำคุกกี้เนยสด", stage_note="เลือกอุณหภูมิเตาอบ", needs_user_advice=True)

        sidecar_json = json.dumps({
            "sentiment": "positive",
            "intensity": 0.6,
            "topic": "baking",
            "summary": "แนะนำให้อบที่ 170 องศา",
            "follow_up": False,
            "companion_facts": [],
            "distress_target": "none",
            "conflict_signal": False,
            "repair_signal": False,
            "companion_emotion": "warmth",
            "confession_signal": False,
            "arc_update": "ได้คำแนะนำเรื่องไฟ 170 องศาแล้ว",
            "user_advice_given": True,
        }, ensure_ascii=False)

        prov = MagicMock()
        prov.model_name = "mock-model"
        prov.supports_images = False
        prov.chat.side_effect = [
            MagicMock(choices=[MagicMock(message=MagicMock(content="โอเคเลย เดี๋ยวลอง 170 องศาดูนะ", tool_calls=None, model_dump=lambda: {"role": "assistant", "content": "โอเคเลย"}))]),
            MagicMock(choices=[MagicMock(message=MagicMock(content=sidecar_json, tool_calls=None, model_dump=lambda: {"role": "assistant", "content": sidecar_json}))]),
        ]

        agent = Agent(provider=prov, verbose=False, session_id="line:Uarc")
        agent.memory.relationship.update_from_sentiment("positive", 0.5)
        for _ in range(6):
            agent.messages.append({"role": "user", "content": "hi"})
            agent.messages.append({"role": "assistant", "content": "hey"})

        volatile = agent._build_volatile_context()
        self.assertIn("ปั่นงานดีไซน์", volatile)
        self.assertIn("ทำคุกกี้เนยสด", volatile)
        self.assertIn("เมย์", volatile)
        self.assertTrue(agent._last_busy_mode_active)

        agent.chat("ลองอบ 170 องศาสัก 12 นาทีดูสิ")
        agent._bg_executor.shutdown(wait=True)
        updated = [a for a in MiniArcStore().list_open() if a.id == arc.id][0]
        self.assertIn("170", updated.user_advice)
        self.assertIn("170", updated.stage_note)

    def test_turn_sidecar_backcompat(self) -> None:
        parsed = TurnSidecar.parse('{"sentiment": "neutral", "intensity": 0.1}')
        self.assertEqual(parsed.arc_update, "")
        self.assertFalse(parsed.user_advice_given)


# ── 6.3 Smart Proactive Pipeline: UserPresence, Hard Gates & D-Reflection ──


class TestSmartProactive63(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_user_presence_histogram_lag_and_ignore_backoff(self) -> None:
        store = UserPresenceStore()
        base = datetime(2026, 12, 10, 20, 0)

        # Cold start (< 10 samples) -> likely_active is True for any hour
        self.assertTrue(store.likely_active("line:U1", 3, now=base))

        for i in range(12):
            store.record_user_activity("line:U1", now=base + timedelta(days=i % 5, minutes=i))
        self.assertTrue(store.likely_active("line:U1", 20, now=base))
        self.assertFalse(store.likely_active("line:U1", 4, now=base))

        # Proactive sent increments persisted ignore_streak & scales min gap
        store.record_proactive_sent("line:U1", now=base)
        store.record_proactive_sent("line:U1", now=base + timedelta(hours=2))
        reloaded = UserPresenceStore()
        self.assertEqual(reloaded.get_ignore_streak("line:U1"), 2)
        self.assertEqual(reloaded.effective_min_gap_minutes("line:U1", base_min_gap=90.0), 360.0)

        # User reply resets ignore_streak and records response_lag_p50
        reloaded.record_user_activity("line:U1", now=base + timedelta(hours=2, minutes=15))
        self.assertEqual(reloaded.get_ignore_streak("line:U1"), 0)
        self.assertEqual(reloaded.response_lag_p50("line:U1"), 900.0)

    def test_persistent_agent_chat_proactive_does_not_record_user_activity(self) -> None:
        prov = _mock_provider("คิดถึงนะ")
        pa = PersistentAgent(
            provider=prov,
            store=SessionStore(str(self.root / "sessions")),
            session_id="line:Upro",
            verbose=False,
        )
        pa.chat_proactive("say good morning")
        self.assertEqual(UserPresenceStore().hourly_histogram("line:Upro"), [0] * 24)

        pa.chat("อรุณสวัสดิ์จ้า")
        self.assertEqual(sum(UserPresenceStore().hourly_histogram("line:Upro")), 1)

    def test_unified_hard_gates(self) -> None:
        store = UserPresenceStore()
        now = datetime(2026, 12, 16, 14, 0)
        checkin = ProactiveCandidate(id="c1", source="checkin", topic="hi", prompt_hint="hi", priority=30)
        bday = ProactiveCandidate(
            id="b1", source="personal_date", topic="birthday", prompt_hint="hbd",
            priority=100, allow_when_busy=True,
        )

        # Quiet hours block
        ok, why = evaluate_hard_gates(
            checkin, session_id="line:U", now=datetime(2026, 12, 16, 2, 0),
            quiet_range=(0, 8), max_daily=6, presence=store,
        )
        self.assertFalse(ok)
        self.assertEqual(why, "quiet_hours")

        # Companion sleeping blocks even personal_date
        ok, why = evaluate_hard_gates(
            bday, session_id="line:U", now=now,
            quiet_range=(0, 8), max_daily=6, companion_availability="sleeping", presence=store,
        )
        self.assertFalse(ok)
        self.assertEqual(why, "companion_sleeping")

        # Companion busy blocks casual checkin, allows personal_date
        ok_c, why_c = evaluate_hard_gates(
            checkin, session_id="line:U", now=now,
            quiet_range=(0, 8), max_daily=6, companion_availability="busy", presence=store,
        )
        self.assertFalse(ok_c)
        self.assertEqual(why_c, "companion_busy")
        ok_b, _ = evaluate_hard_gates(
            bday, session_id="line:U", now=now,
            quiet_range=(0, 8), max_daily=6, companion_availability="busy", presence=store,
        )
        self.assertTrue(ok_b)

        # Ignore streak >= 3 blocks casual checkin (check at 21:00 after sends at 09:00..11:00 -> gap > 720m)
        base_sent = datetime(2026, 12, 16, 9, 0)
        for h in (0, 1, 2):
            store.record_proactive_sent("line:U", now=base_sent + timedelta(hours=h))
        ok_i, why_i = evaluate_hard_gates(
            checkin, session_id="line:U", now=datetime(2026, 12, 16, 23, 30),
            quiet_range=(0, 8), max_daily=6, presence=store,
        )
        self.assertFalse(ok_i)
        self.assertEqual(why_i, "ignore_streak_paused")

    def test_d_reflection_defer_and_end_to_end_tick(self) -> None:
        self._write_cfg({"proactive": {"enabled": True, "dReflection": True, "maxDaily": 6}})
        plan = life_sim.parse_llm_plan_output(
            json.dumps({"slots": [{"start": "08:00", "end": "22:00", "activity": "relaxing", "availability": "free"}]}),
            date_str="2026-12-16",
        )
        life_sim.save_structured_plan(plan)
        cb = life_sim.enqueue_delayed_callback(
            session_id="line:U9",
            channel="line",
            target_id="U9",
            topic_summary="ถามเรื่องร้านราเม็ง",
            next_free_hhmm="14:00",
            now=datetime(2026, 12, 16, 13, 30),
        )

        # Case 1: D-Reflection defers -> saves draft, zero LINE push
        defer_prov = _mock_provider('{"action": "defer", "selected_id": "callback:' + cb.id + '", "reason": "wait"}')
        store_s = SessionStore(str(self.root / "sessions"))
        sm = SessionManager(
            store=store_s,
            agent_factory=lambda sid: PersistentAgent(provider=defer_prov, store=store_s, session_id=sid, verbose=False),
        )
        agent = sm.get_or_create("line:U9")
        agent.memory.relationship.update_from_sentiment("positive", 0.5)
        line_bot = MagicMock()
        line_bot._session_id.side_effect = lambda uid: f"line:{uid}"
        line_bot.quota = LinePushQuota(path=self.root / "q.json", monthly_cap=100)
        line_bot.send_message = AsyncMock(return_value=True)

        pm = ProactiveMessenger(session_manager=sm, line_bot=line_bot)
        asyncio.run(pm._tick("U9", channel="line", now=datetime(2026, 12, 16, 14, 5)))
        line_bot.send_message.assert_not_awaited()
        drafts = load_proactive_drafts(now=datetime(2026, 12, 16, 14, 5))
        self.assertTrue(any(d.id == f"callback:{cb.id}" for d in drafts))

        # Case 2: D-Reflection sends -> delivers message, marks callback delivered & clears draft
        send_prov = MagicMock()
        send_prov.chat.side_effect = [
            MagicMock(choices=[MagicMock(message=MagicMock(content='{"action": "send", "selected_id": "callback:' + cb.id + '", "reason": "good time"}', tool_calls=None))]),
            MagicMock(choices=[MagicMock(message=MagicMock(content="กลับมาแล้วนะ เรื่องร้านราเม็งเมื่อกี้คือร้านนี้อร่อยมาก!", tool_calls=None, model_dump=lambda: {"role": "assistant", "content": "กลับมาแล้วนะ"}))]),
        ]
        agent.provider = send_prov
        with patch.object(pm, "_maybe_send_selfie", AsyncMock()):
            asyncio.run(pm._tick("U9", channel="line", now=datetime(2026, 12, 16, 14, 10)))

        line_bot.send_message.assert_awaited_once()
        self.assertEqual(life_sim.get_due_callbacks(now=datetime(2026, 12, 16, 14, 15), session_id="line:U9"), [])
        self.assertEqual(UserPresenceStore().get_ignore_streak("line:U9"), 1)
        self.assertEqual(load_proactive_drafts(now=datetime(2026, 12, 16, 14, 10)), [])

    def test_d_reflection_fallback_when_disabled_or_bad_json(self) -> None:
        cands = [
            ProactiveCandidate(id="low", source="checkin", topic="hi", prompt_hint="hi", priority=30),
            ProactiveCandidate(id="high", source="wishlist", topic="sushi", prompt_hint="sushi", priority=75),
        ]
        self._write_cfg({"proactive": {"dReflection": False}})
        res = select_best_candidate_d_reflection(_mock_provider("not json"), cands, {})
        self.assertEqual(res["action"], "send")
        self.assertEqual(res["selected_id"], "high")

        self._write_cfg({"proactive": {"dReflection": True}})
        res2 = select_best_candidate_d_reflection(_mock_provider("not json"), cands, {})
        self.assertEqual(res2["action"], "send")
        self.assertEqual(res2["selected_id"], "high")


if __name__ == "__main__":
    unittest.main()
