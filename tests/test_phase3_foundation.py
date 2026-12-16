"""Unit tests for Phase 3 (Core Foundation & Micro-Chat Realism, 3.1 - 3.8)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from herandhim import config
from herandhim.channels.line_bot import LineBot, LinePushQuota
from herandhim.core.agent import Agent
from herandhim.core.humanize import (
    balance_line_bubbles,
    estimate_typing_seconds,
    line_loading_seconds,
)
from herandhim.core.jsonl_utils import (
    append_jsonl,
    inspect_jsonl_health,
    read_jsonl,
    rewrite_jsonl_atomic,
)
from herandhim.core.memory.emotional_graph import EmotionalGraph
from herandhim.core.memory.manager import MemoryManager
from herandhim.core.memory.temporal_index import TemporalMemoryIndex
from herandhim.core.say_vs_do import check_say_vs_do
from herandhim.core.thai_style import (
    build_thai_rhythm_directive,
    clean_thai_ai_slop,
    count_consecutive_assistant_questions,
    ends_with_question,
)
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.doctor import format_doctor_report, run_doctor
from herandhim.session_manager import SessionManager
from herandhim.windows_service import build_task_xml, install_service, service_status, uninstall_service


def _mock_provider(reply_text: str = "โอเคเลย"):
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


class TestResilientJsonlAndSidecar(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_jsonl_skips_corrupt_and_non_dict_lines(self):
        p = self.root / "bad.jsonl"
        p.write_text(
            '{"a": 1}\n{not valid json\n[1, 2, 3]\n\n{"b": "ไทย"}\n',
            encoding="utf-8",
        )
        rows = read_jsonl(p)
        self.assertEqual(rows, [{"a": 1}, {"b": "ไทย"}])
        health = inspect_jsonl_health(p)
        self.assertEqual(health, {"total_lines": 4, "valid_lines": 2, "corrupt_lines": 2})

    def test_append_and_atomic_rewrite_and_readers(self):
        affect_dir = self.root / "affect"
        eg_path = affect_dir / "emotional_graph.jsonl"
        affect_dir.mkdir(parents=True, exist_ok=True)
        eg_path.write_text("CORRUPT_LINE\n", encoding="utf-8")

        eg = EmotionalGraph(str(affect_dir))
        eg.add_event("coffee", "positive", 0.8, "ชอบกาแฟดำ")
        events = eg.get_recent(days=7)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["topic"], "coffee")

        mem_dir = self.root / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        (mem_dir / "timeline.jsonl").write_text("{broken\n", encoding="utf-8")
        idx = TemporalMemoryIndex(str(mem_dir))
        self.assertEqual(idx.get_topics(), [])

        target = self.root / "rewrite.jsonl"
        self.assertTrue(append_jsonl(target, {"x": 1}))
        self.assertTrue(rewrite_jsonl_atomic(target, [{"x": 2}, {"x": 3}]))
        self.assertEqual(read_jsonl(target), [{"x": 2}, {"x": 3}])

    def test_turn_sidecar_parse_and_companion_facts_consistency(self):
        raw = """```json
        {
          "sentiment": "positive",
          "intensity": 0.75,
          "topic": "food preference",
          "summary": "Talked about hating cilantro in noodle soup",
          "follow_up": false,
          "companion_facts": [
            {"key": "Dislikes Food!", "value": "ไม่กินผักชีเด็ดขาด"},
            {"key": "morning_mishap", "value": "ทำกาแฟหกใส่โต๊ะเมื่อเช้า"}
          ],
          "distress_target": "none",
          "conflict_signal": false
        }
        ```"""
        res = TurnSidecar.parse(raw)
        self.assertEqual(res.sentiment, "positive")
        self.assertAlmostEqual(res.intensity, 0.75)
        self.assertEqual(res.companion_facts[0]["key"], "dislikes_food")

        mem_dir = self.root / "mem"
        mm = MemoryManager(str(mem_dir))
        mm.remember_companion_fact("dislikes_food", "ไม่กินผักชี")
        self.assertEqual(mm.get_companion_fact("dislikes_food"), "ไม่กินผักชี")
        # Updating same key overwrites cleanly (no contradiction)
        mm.remember_companion_fact("dislikes_food", "ไม่กินผักชีและขึ้นฉ่าย")
        mm2 = MemoryManager(str(mem_dir))
        self.assertEqual(mm2.get_companion_fact("dislikes_food"), "ไม่กินผักชีและขึ้นฉ่าย")

    def test_turn_sidecar_failure_returns_none_and_skips_affect_write(self):
        failing_provider = MagicMock()
        failing_provider.chat.side_effect = RuntimeError("API timeout")
        self.assertIsNone(TurnSidecar.analyze(failing_provider, "สวัสดี", "หวัดดีจ้า"))

        ctx_dir = self.root / "ctx_fail"
        for sub in ("memory", "skills", "knowledge", "persona", "soul", "profile", "calendar", "tools"):
            (ctx_dir / sub).mkdir(parents=True, exist_ok=True)
        agent = Agent(
            provider=failing_provider,
            memory_dir=str(ctx_dir / "memory"),
            skills_dirs=[str(ctx_dir / "skills")],
            knowledge_path=str(ctx_dir / "knowledge"),
            persona_path=str(ctx_dir / "persona"),
            soul_path=str(ctx_dir / "soul"),
            profile_path=str(ctx_dir / "profile"),
            calendar_path=str(ctx_dir / "calendar"),
            tools_path=str(ctx_dir / "tools"),
        )
        agent._do_affect_analysis("วันนี้เหนื่อยมาก", "สู้ๆ นะ")
        self.assertEqual(agent.memory.emotional_graph.get_recent(days=7), [])
        self.assertEqual(agent.memory.timeline.get_topics(), [])


class TestAmbientRecallAndBudget(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        self._tmp.cleanup()

    def test_ambient_recall_and_read_full_memory(self):
        mem_dir = self.root / "context" / "memory"
        mm = MemoryManager(str(mem_dir))
        long_note = "ชอบกินชาเขียวปั่นหวานน้อยร้านหน้าปากซอย " + ("รายละเอียดเพิ่มเติม " * 15)
        mm.remember(long_note, key="favorite_drink")
        mm.remember_companion_fact("pet_habit", "เจ้าเหมียวชอบมานอนทับคีย์บอร์ดทุกเช้า")

        hits = mm.ambient_recall("ชาเขียวปั่นหวานน้อย", top_k=4, snippet_chars=60)
        self.assertTrue(any(h["id"] == "favorite_drink" and h["truncated"] for h in hits))

        comp_hits = mm.ambient_recall("เจ้าเหมียวคีย์บอร์ด", top_k=4, snippet_chars=60)
        self.assertTrue(any(h["id"] == "companion_fact:pet_habit" for h in comp_hits))

        full = mm.read_full_memory("favorite_drink")
        self.assertIn("รายละเอียดเพิ่มเติม", full)
        self.assertIn("เจ้าเหมียว", mm.read_full_memory("companion_fact:pet_habit"))

    def test_volatile_budget_and_static_prefix_stability(self):
        blocks = [
            (0, "CRITICAL_CLOCK"),
            (1, "AMBIENT_MEMORY"),
            (2, "LOADED_MEMORY_" + ("x" * 200)),
            (3, "HUGE_SCHEDULE_" + ("y" * 5000)),
        ]
        packed = Agent._apply_volatile_budget(blocks, max_chars=400)
        self.assertIn("CRITICAL_CLOCK", packed)
        self.assertIn("AMBIENT_MEMORY", packed)
        self.assertNotIn("HUGE_SCHEDULE", packed)
        self.assertLessEqual(len(packed), 420)

        ctx_dir = self.root / "context"
        for sub in ("memory", "skills", "knowledge", "persona", "soul", "profile", "calendar", "tools"):
            (ctx_dir / sub).mkdir(parents=True, exist_ok=True)
        (ctx_dir / "soul" / "SOUL.md").write_text("นิสัยอบอุ่น", encoding="utf-8")

        agent = Agent(
            provider=_mock_provider("จ้า"),
            memory_dir=str(ctx_dir / "memory"),
            skills_dirs=[str(ctx_dir / "skills")],
            knowledge_path=str(ctx_dir / "knowledge"),
            persona_path=str(ctx_dir / "persona"),
            soul_path=str(ctx_dir / "soul"),
            profile_path=str(ctx_dir / "profile"),
            calendar_path=str(ctx_dir / "calendar"),
            tools_path=str(ctx_dir / "tools"),
        )
        prefix_before = agent.messages[0]["content"]
        agent.memory.remember("ชอบชาไทย", key="drink")
        _ = agent._get_pruned_messages()
        self.assertEqual(agent.messages[0]["content"], prefix_before)
        self.assertIn("read_full_memory", prefix_before)


class TestIdleOnlyCompaction(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        self._tmp.cleanup()

    def _make_agent(self, threshold: int = 100) -> Agent:
        ctx_dir = self.root / "context"
        for sub in ("memory", "skills", "knowledge", "persona", "soul", "profile", "calendar", "tools"):
            (ctx_dir / sub).mkdir(parents=True, exist_ok=True)
        provider = _mock_provider("สรุปสั้นๆ")
        return Agent(
            provider=provider,
            memory_dir=str(ctx_dir / "memory"),
            skills_dirs=[str(ctx_dir / "skills")],
            knowledge_path=str(ctx_dir / "knowledge"),
            persona_path=str(ctx_dir / "persona"),
            soul_path=str(ctx_dir / "soul"),
            profile_path=str(ctx_dir / "profile"),
            calendar_path=str(ctx_dir / "calendar"),
            tools_path=str(ctx_dir / "tools"),
            auto_compaction=True,
            compaction_threshold=threshold,
            compaction_recent_keep=2,
        )

    def test_defers_mid_chat_below_emergency_cap_and_compacts_when_idle(self):
        from herandhim.core.compaction import estimate_tokens
        agent = self._make_agent(threshold=1000)
        base_tokens = estimate_tokens(agent.messages)
        agent.compaction_threshold = base_tokens + 400
        agent.idle_only_compaction = True
        agent.emergency_compaction_multiplier = 2.0
        # Add ~1000 chat tokens: above threshold (base + 400), below 2x emergency cap
        for i in range(6):
            agent.messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": "a" * 650})

        self.assertFalse(agent._maybe_auto_compact())
        self.assertEqual(agent.compaction_count, 0)

        # Not idle long enough -> still skipped
        agent._last_activity_ts = time.time() - 60
        self.assertFalse(agent.maybe_idle_compact(idle_minutes=15.0))

        # Idle past threshold -> compacts cleanly
        agent._last_activity_ts = time.time() - (20 * 60)
        self.assertTrue(agent.maybe_idle_compact(idle_minutes=15.0))
        self.assertEqual(agent.compaction_count, 1)


class TestThaiStyleAndSayVsDo(unittest.TestCase):
    def test_thai_question_detection_and_rhythm_directive(self):
        self.assertTrue(ends_with_question("วันนี้เหนื่อยไหม"))
        self.assertTrue(ends_with_question("กินข้าวกับอะไรอะ?"))
        self.assertFalse(ends_with_question("เก่งมากเลยวันนี้ พักผ่อนเยอะๆ นะ"))

        msgs = [
            {"role": "user", "content": "เหนื่อยจัง"},
            {"role": "assistant", "content": "งานหนักเหรอวันนี้"},
            {"role": "user", "content": "อืม ประชุมทั้งวัน"},
            {"role": "assistant", "content": "แล้วได้กินข้าวหรือยังนะ"},
        ]
        streak = count_consecutive_assistant_questions(msgs)
        self.assertEqual(streak, 2)
        directive = build_thai_rhythm_directive(streak)
        self.assertIn("ห้ามจบประโยคด้วยคำถาม", directive)

    def test_clean_thai_ai_slop(self):
        dirty = "โอเคเลย — เข้าใจนะ\nฉันอยู่ตรงนี้เพื่อคุณเสมอ\nอย่าลืมดื่มน้ำอุ่นเยอะๆ นะ!"
        cleaned = clean_thai_ai_slop(dirty)
        self.assertNotIn("—", cleaned)
        self.assertNotIn("ฉันอยู่ตรงนี้เพื่อคุณเสมอ", cleaned)
        self.assertNotIn("ดื่มน้ำอุ่นเยอะๆ", cleaned)
        self.assertIn("โอเคเลย", cleaned)

    def test_say_vs_do_detection(self):
        m1 = check_say_vs_do("จดวันสำคัญไว้ให้เรียบร้อยแล้วนะ!", tools_called=[])
        self.assertTrue(any(m["action"] == "save_date" for m in m1))

        m2 = check_say_vs_do("จดวันสำคัญไว้ให้เรียบร้อยแล้วนะ!", tools_called=["remember_date"])
        self.assertEqual(m2, [])

        m3 = check_say_vs_do("ถ่ายรูปส่งให้แล้วนะ ดูสิ", tools_called=[])
        self.assertTrue(any(m["action"] == "send_photo" for m in m3))


class TestLineDebounceAndPacing(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

        self.agent = MagicMock()
        self.agent.soul_instruction = "warm thai girlfriend"
        self.agent.persona_instruction = ""
        self.agent.consume_attachments.return_value = []
        self.agent.chat.return_value = "ฟองหนึ่ง\n\nฟองสอง\n\nฟองสาม"

        self.sm = MagicMock(spec=SessionManager)
        self.sm.get_or_create.return_value = self.agent
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=None)
        ctx.__aexit__ = AsyncMock(return_value=None)
        self.sm.acquire.return_value = ctx

    def tearDown(self) -> None:
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        self._tmp.cleanup()

    def test_humanize_pacing_helpers(self):
        self.assertEqual(line_loading_seconds(10), 5)
        self.assertEqual(line_loading_seconds(250) % 5, 0)
        self.assertGreaterEqual(estimate_typing_seconds("สวัสดี"), 0.6)
        balanced = balance_line_bubbles(["a", "b", "c", "d"], max_bubbles=3)
        self.assertEqual(len(balanced), 3)

    async def test_inbound_text_debounce_coalesces_bubbles_and_uses_latest_reply_token(self):
        client = MagicMock()
        client.post = AsyncMock(return_value=MagicMock(status_code=200, text="{}"))
        quota = LinePushQuota(path=self.root / "q.json", monthly_cap=50)
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            text_debounce_sec=0.05,
            burst_mode="economy",
            http_client=client,
            quota=quota,
        )

        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            await bot.handle_webhook_payload({
                "events": [
                    {
                        "type": "message",
                        "replyToken": "rt-old",
                        "source": {"type": "user", "userId": "U1"},
                        "message": {"id": "m1", "type": "text", "text": "เธอ"},
                    },
                    {
                        "type": "message",
                        "replyToken": "rt-new",
                        "source": {"type": "user", "userId": "U1"},
                        "message": {"id": "m2", "type": "text", "text": "อยู่ไหม"},
                    },
                ]
            })
            await asyncio.sleep(0.12)

        self.agent.chat.assert_called_once_with("เธอ\nอยู่ไหม")
        reply_calls = [
            c for c in client.post.call_args_list
            if str(c.args[0]).endswith("/message/reply")
        ]
        self.assertEqual(len(reply_calls), 1)
        payload = reply_calls[0].kwargs["json"]
        self.assertEqual(payload["replyToken"], "rt-new")
        self.assertEqual(len(payload["messages"]), 3)
        self.assertEqual(quota.status()["used"], 0)  # economy mode spent 0 push quota
        await bot.stop_async()

    async def test_realistic_burst_mode_pushes_subsequent_bubbles(self):
        client = MagicMock()
        client.post = AsyncMock(return_value=MagicMock(status_code=200, text="{}"))
        quota = LinePushQuota(path=self.root / "q2.json", monthly_cap=50)
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            text_debounce_sec=0.0,
            burst_mode="realistic",
            http_client=client,
            quota=quota,
        )

        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0), \
             patch("herandhim.channels.line_bot.estimate_typing_seconds", return_value=0.01):
            await bot.handle_webhook_payload({
                "events": [
                    {
                        "type": "message",
                        "replyToken": "rt-1",
                        "source": {"type": "user", "userId": "U1"},
                        "message": {"id": "m1", "type": "text", "text": "ว่าไง"},
                    }
                ]
            })

        reply_calls = [c for c in client.post.call_args_list if str(c.args[0]).endswith("/message/reply")]
        push_calls = [c for c in client.post.call_args_list if str(c.args[0]).endswith("/message/push")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(len(push_calls), 2)
        self.assertEqual(quota.status()["used"], 2)
        await bot.stop_async()

    async def test_remember_their_photo_sets_summary_for_routing_collapse(self):
        client = MagicMock()
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        vision_agent = MagicMock()
        vision_agent.provider = _mock_provider("a cozy matcha latte on a wooden table")
        vision_agent.provider.supports_images = True
        vision_agent.memory = MagicMock()
        image_part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}
        await bot._remember_their_photo(vision_agent, image_part)
        self.assertEqual(
            image_part["image_url"].get("summary"),
            "a cozy matcha latte on a wooden table",
        )
        await bot.stop_async()

    def test_web_index_handles_bubble_frames_without_duplicate_response(self):
        html_path = Path(__file__).resolve().parent.parent / "herandhim" / "web" / "static" / "index.html"
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("data.type === 'bubble'", html)
        self.assertIn("Array.isArray(data.bubbles) && data.bubbles.length > 1", html)
        self.assertIn("if (hasImage || msg.startsWith('/'))", html)
        self.assertIn("if (data.type === 'thinking') {", html)


class TestWindowsServiceAndDoctor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_base = config._HERANDHIM_BASE
        config._HERANDHIM_BASE = self.root
        config.reset()

    def tearDown(self) -> None:
        config._HERANDHIM_BASE = self._prev_base
        config.reset()
        self._tmp.cleanup()

    def test_build_task_xml_schema_13_least_privilege(self):
        xml_str = build_task_xml(
            task_name="HerAndHimTest",
            python_exe=r"C:\Python311\pythonw.exe",
            working_dir=r"D:\Work\komorebi-ai",
            user_id=r"PC\user",
        )
        root = ET.fromstring(xml_str.split("?>", 1)[1].strip())
        self.assertEqual(root.attrib.get("version"), "1.3")
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root.find(".//t:RunLevel", ns).text, "LeastPrivilege")
        self.assertEqual(root.find(".//t:LogonType", ns).text, "InteractiveToken")
        self.assertEqual(root.find(".//t:RestartOnFailure/t:Interval", ns).text, "PT1M")
        self.assertIsNotNone(root.find(".//t:LogonTrigger", ns))

    def test_install_uninstall_status_mocked_schtasks(self):
        with patch("herandhim.windows_service.os.name", "nt"), \
             patch("herandhim.windows_service.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="SUCCESS: created", stderr="")
            ok, msg = install_service("HerAndHimTest", working_dir=str(self.root))
            self.assertTrue(ok)
            self.assertIn("SUCCESS", msg)

            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="Status: Ready\nLast Result: 0\nNext Run Time: N/A\n",
                stderr="",
            )
            st = service_status("HerAndHimTest")
            self.assertTrue(st["installed"])
            self.assertEqual(st["status"], "Ready")

            mock_run.return_value = MagicMock(returncode=0, stdout="SUCCESS: deleted", stderr="")
            ok_del, _ = uninstall_service("HerAndHimTest")
            self.assertTrue(ok_del)

    def test_doctor_report_flags_missing_key_and_passes_when_configured(self):
        cfg_file = self.root / "herandhim.json"
        cfg_file.write_text(json.dumps({"llm": {"provider": "ollama"}}), encoding="utf-8")
        with patch.dict(os.environ, {}, clear=False):
            report = run_doctor(config_path=str(cfg_file))
        self.assertTrue(report["ok"])
        rendered = format_doctor_report(report)
        self.assertIn("Status: READY", rendered)

        cfg_file.write_text(json.dumps({"llm": {"provider": "deepseek"}}), encoding="utf-8")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            report_fail = run_doctor(config_path=str(cfg_file))
        self.assertFalse(report_fail["ok"])
        self.assertIn("ACTION REQUIRED", format_doctor_report(report_fail))


if __name__ == "__main__":
    unittest.main()
