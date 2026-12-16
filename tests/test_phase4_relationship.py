"""Unit tests for Phase 4 (Getting Started & Relationship Progression, 4.1 - 4.4)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient
import httpx

from herandhim import companion, config
from herandhim.channels.line_bot import LineBot
from herandhim.core.agent import Agent
from herandhim.core.first_meet import (
    build_first_greeting,
    build_first_meet_directive,
    build_line_quick_reply,
    build_starter_chips,
)
from herandhim.core.memory.emotional_graph import RelationshipStore
from herandhim.core.memory.milestones import MilestoneManager
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.scheduler.proactive import _build_prompt as build_proactive_prompt
from herandhim.session_manager import SessionManager
from herandhim.web.app import create_app


def _mock_provider(reply_text: str = "สวัสดีจ้า"):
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


class TestPhase4ConfigAndUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        from herandhim.core.storage import StorageManager
        from herandhim.web import app as web_app
        web_app._reset_agent()
        StorageManager.reset_for_tests()
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        try:
            self._tmp.cleanup()
        except OSError:
            pass

    def test_relationship_config_defaults_and_companion_choices(self):
        self.assertEqual(config.relationship_start_mode(), "just_met")
        self.assertEqual(config.relationship_pacing(), "balanced")

        choices = {
            "userName": "มิ้น",
            "userGender": "female",
            "userAge": "26-35",
            "userCountry": "TH",
            "userLanguage": "th",
            "companionGender": "male",
            "companionName": "ไค",
            "companionAge": "26-35",
            "companionOccupation": "designer",
            "companionCountry": "TH",
            "archetype": "playful",
            "dynamic": "romance",
            "tone": "casual",
            "proactivity": "attentive",
            "stress": "listen",
            "deepTalk": "everyday",
            "traits": ["affectionate", "empathetic", "playful"],
            "relationshipStartMode": "dating",
            "relationshipPacing": "slow_burn",
        }
        cleaned = companion.apply_choices(choices)
        self.assertEqual(cleaned["relationshipStartMode"], "dating")
        self.assertEqual(cleaned["relationshipPacing"], "slow_burn")

        cfg = config.load()
        self.assertEqual(cfg["relationship"]["startMode"], "dating")
        self.assertEqual(cfg["relationship"]["pacing"], "slow_burn")
        self.assertEqual(config.relationship_start_mode(), "dating")
        self.assertEqual(config.relationship_pacing(), "slow_burn")

        rel = RelationshipStore(str(self.root / "context" / "affect"))
        self.assertEqual(rel.get_stage(), "dating")
        self.assertGreaterEqual(rel.get_closeness(), 50.0)

    def test_web_ui_has_getting_started_3_buttons_and_starter_chips(self):
        html_path = Path(__file__).resolve().parent.parent / "herandhim" / "web" / "static" / "index.html"
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("id=\"getting-started-modal\"", html)
        self.assertIn("เริ่มคุยบนเว็บเลย", html)
        self.assertIn("เชื่อมต่อ LINE", html)
        self.assertIn("เชื่อมต่อ Telegram", html)
        self.assertIn("id=\"starter-chips\"", html)
        self.assertIn("cfg-relationship-startMode", html)
        self.assertIn("cfg-relationship-pacing", html)
        self.assertIn("_wizardChoices.relationshipStartMode = _wizardChoices.relationshipStartMode || 'just_met'", html)
        self.assertIn("_wizardChoices.relationshipPacing = _wizardChoices.relationshipPacing || 'balanced'", html)


class TestPhase4SentimentAndProgression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        from herandhim.core.storage import StorageManager
        from herandhim.web import app as web_app
        web_app._reset_agent()
        StorageManager.reset_for_tests()
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        try:
            self._tmp.cleanup()
        except OSError:
            pass

    def test_sidecar_extracts_external_vs_companion_target_and_confession(self):
        ext_res = TurnSidecar.parse(json.dumps({
            "sentiment": "negative",
            "intensity": 0.8,
            "topic": "work burnout",
            "summary": "User vented about exhausting boss",
            "follow_up": True,
            "distress_target": "external",
            "conflict_signal": False,
            "confession_signal": False,
        }))
        self.assertEqual(ext_res.sentiment_target, "external")
        self.assertFalse(ext_res.confession_signal)

        comp_res = TurnSidecar.parse(json.dumps({
            "sentiment": "negative",
            "intensity": 0.9,
            "topic": "argument",
            "summary": "User yelled at companion",
            "follow_up": True,
            "distress_target": "companion",
            "conflict_signal": True,
            "confession_signal": True,
        }))
        self.assertEqual(comp_res.sentiment_target, "companion")
        self.assertTrue(comp_res.conflict_signal)
        self.assertTrue(comp_res.confession_signal)

    def test_external_venting_increases_trust_while_companion_hurt_decreases(self):
        store = RelationshipStore(str(self.root / "affect"), start_mode="just_met")
        initial = store.get_all()
        self.assertEqual(store.get_stage(), "just_met")
        self.assertAlmostEqual(initial["trust"], 12.0)

        # 4.2: External negative venting increases trust & intimacy
        store.update_from_sentiment("negative", 0.8, target="external", today="2026-12-01")
        after_vent = store.get_all()
        self.assertGreater(after_vent["trust"], initial["trust"])
        self.assertGreater(after_vent["intimacy"], initial["intimacy"])

        # 4.2: Direct companion conflict reduces temperature & trust
        store.update_from_sentiment("negative", 0.8, target="companion", today="2026-12-01")
        after_hurt = store.get_all()
        self.assertLess(after_hurt["relationship_temperature"], after_vent["relationship_temperature"])
        self.assertLess(after_hurt["trust"], after_vent["trust"])

    def test_hybrid_daily_cap_and_milestone_gate(self):
        store = RelationshipStore(str(self.root / "affect2"), start_mode="just_met")
        # Spamming 20 positive messages in a single day cannot bypass daily cap
        for _ in range(20):
            store.update_from_sentiment("positive", 1.0, today="2026-12-01", pacing="balanced")
        self.assertLessEqual(store.get_closeness(), 12.0 + 6.5 + 0.1)
        self.assertEqual(store.get_stage(), "just_met")
        self.assertFalse(store.can_accept_confession(pacing="balanced"))

        # Progress across 5 distinct active days in balanced pacing
        for d in range(2, 8):
            for _ in range(5):
                store.update_from_sentiment("positive", 1.0, today=f"2026-12-{d:02d}", pacing="balanced")
        # Milestone gate caps closeness below 50 until confession is confirmed
        self.assertEqual(store.get_stage(), "getting_close")
        self.assertLessEqual(store.get_closeness(), 49.5)
        self.assertTrue(store.can_accept_confession(pacing="balanced"))

        # Confirm dating unlocks 'dating' stage + anniversary milestone
        self.assertTrue(store.confirm_dating("2026-12-07"))
        self.assertEqual(store.get_stage(), "dating")
        self.assertGreaterEqual(store.get_closeness(), 52.0)

        mm = MilestoneManager(str(self.root / "rel"))
        anniv = mm.set_dating_anniversary("2026-12-07")
        self.assertEqual(anniv, "2026-12-07")

        # Dating anniversary triggers even if first_chat_date was never set
        from datetime import date, timedelta
        thirty_days_ago = (date.today() - timedelta(days=30)).isoformat()
        mm2 = MilestoneManager(str(self.root / "rel_no_first"))
        mm2.set_dating_anniversary(thirty_days_ago)
        is_spec, label = mm2.is_special_day()
        self.assertTrue(is_spec)
        self.assertIn("1", label)

    def test_proactive_prompt_adapts_by_stage(self):
        from datetime import datetime
        cfg_file = self.root / "herandhim.json"
        cfg_file.write_text(json.dumps({"agent": {"language": "th"}}), encoding="utf-8")
        config.load(str(cfg_file), force=True)

        fake_agent = MagicMock()
        fake_agent.memory.relationship.get_stage.return_value = "just_met"
        fake_agent.memory.emotional_graph.get_recent.return_value = []
        prompt_jm = build_proactive_prompt(datetime(2026, 12, 16, 10, 0), agent=fake_agent)
        self.assertIn("เพิ่งรู้จักกันใหม่ๆ", prompt_jm)

        fake_agent.memory.relationship.get_stage.return_value = "dating"
        prompt_dt = build_proactive_prompt(datetime(2026, 12, 16, 10, 0), agent=fake_agent)
        self.assertIn("เป็นแฟนกันแล้ว", prompt_dt)


class TestPhase4FirstMeetAndChannels(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        from herandhim.core.storage import StorageManager
        from herandhim.web import app as web_app
        web_app._reset_agent()
        StorageManager.reset_for_tests()
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        try:
            self._tmp.cleanup()
        except OSError:
            pass

    def _make_agent(self, reply_text: str = "สวัสดี~ เราชื่อโคมินะ") -> Agent:
        ctx_dir = self.root / "context"
        for sub in ("memory", "skills", "knowledge", "persona", "soul", "profile", "calendar", "tools", "affect", "relationship"):
            (ctx_dir / sub).mkdir(parents=True, exist_ok=True)
        (ctx_dir / "soul" / "SOUL.md").write_text("นิสัยอบอุ่น", encoding="utf-8")
        return Agent(
            provider=_mock_provider(reply_text),
            memory_dir=str(ctx_dir / "memory"),
            skills_dirs=[str(ctx_dir / "skills")],
            knowledge_path=str(ctx_dir / "knowledge"),
            persona_path=str(ctx_dir / "persona"),
            soul_path=str(ctx_dir / "soul"),
            profile_path=str(ctx_dir / "profile"),
            calendar_path=str(ctx_dir / "calendar"),
            tools_path=str(ctx_dir / "tools"),
        )

    def test_first_meet_helpers_and_agent_greeting(self):
        cfg_file = self.root / "herandhim.json"
        cfg_file.write_text(json.dumps({"agent": {"language": "th"}}), encoding="utf-8")
        config.load(str(cfg_file), force=True)

        chips = build_starter_chips("just_met", is_thai=True)
        self.assertEqual(len(chips), 4)
        qr = build_line_quick_reply(chips)
        self.assertEqual(len(qr["items"]), 4)
        self.assertEqual(qr["items"][0]["action"]["type"], "message")
        self.assertLessEqual(len(qr["items"][0]["action"]["label"]), 20)

        directive = build_first_meet_directive(0, "just_met", is_thai=True)
        self.assertIn("First-Meet", directive)
        self.assertEqual(build_first_meet_directive(5, "just_met", is_thai=True), "")

        greeting_fallback = build_first_greeting(
            stage="just_met", bot_name="โคมิ", user_name="มิ้น", is_thai=True, bot_hour=9,
        )
        self.assertIn("โคมิ", greeting_fallback)

        agent = self._make_agent("สวัสดีมิ้น เราชื่อโคมินะ 😊")
        res = agent.generate_first_greeting()
        self.assertIn("โคมิ", res["greeting"])
        self.assertEqual(len(res["starters"]), 4)
        self.assertEqual(res["stage"], "just_met")
        # Calling again when history is non-empty returns empty greeting
        res2 = agent.generate_first_greeting()
        self.assertEqual(res2["greeting"], "")

    async def test_line_follow_and_start_include_quick_reply(self):
        cfg_file = self.root / "herandhim.json"
        cfg_file.write_text(json.dumps({"agent": {"language": "th"}}), encoding="utf-8")
        config.load(str(cfg_file), force=True)

        sent_payloads: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        agent = self._make_agent("สวัสดี~ เพิ่งได้คุยกันบน LINE เลยนะ")
        sm = MagicMock(spec=SessionManager)
        sm.get_or_create.return_value = agent

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        await bot.handle_webhook_payload({
            "events": [{
                "type": "follow",
                "replyToken": "rt-follow",
                "source": {"type": "user", "userId": "U99"},
            }]
        })
        await bot.stop_async()
        await client.aclose()

        self.assertEqual(len(sent_payloads), 1)
        msg_obj = sent_payloads[0]["messages"][0]
        self.assertIn("LINE", msg_obj["text"])
        self.assertIn("quickReply", msg_obj)
        self.assertEqual(len(msg_obj["quickReply"]["items"]), 4)

    def test_web_greeting_endpoint_and_relationship_validation(self):
        cfg_file = self.root / "herandhim.json"
        cfg_file.write_text(json.dumps({
            "agent": {"language": "th"},
            "relationship": {"startMode": "just_met", "pacing": "balanced"},
        }), encoding="utf-8")
        config.load(str(cfg_file), force=True)

        app = create_app(provider=_mock_provider("หวัดดี~ เพิ่งรู้จักกันเลยนะ"))
        with TestClient(app) as client:
            r = client.get("/api/chat/greeting")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertTrue(body["greeting"])
            self.assertEqual(len(body["starters"]), 4)
            self.assertEqual(body["stage"], "just_met")

            r_bad = client.post("/api/config", json={"patch": {"relationship": {"pacing": "warp_speed"}}})
            self.assertEqual(r_bad.status_code, 400)

            r_ok = client.post("/api/config", json={"patch": {"relationship": {"startMode": "dating", "pacing": "fast"}}})
            self.assertEqual(r_ok.status_code, 200)
            rel = RelationshipStore(str(self.root / "context" / "affect"))
            self.assertEqual(rel.get_stage(), "dating")


if __name__ == "__main__":
    unittest.main()
