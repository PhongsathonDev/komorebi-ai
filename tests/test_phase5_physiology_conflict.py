"""Unit tests for Phase 5 (Inner Physiology & Healthy Conflict, 5.1 - 5.3)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from herandhim import config
from herandhim.core import humanize
from herandhim.core.agent import Agent
from herandhim.core.body_state import (
    BodyState,
    compute_body_state,
    compute_influence_hints,
    format_physiology_directive,
)
from herandhim.core.emotion_state import (
    EMOTION_BASELINES,
    EmotionalState,
    MAX_RESIDUE_ITEMS,
)
from herandhim.core.image_gen import selfie as selfie_mod
from herandhim.core.memory.conflict import ConflictStore
from herandhim.core.memory.emotional_graph import RelationshipStore
from herandhim.core.persistent_agent import PersistentAgent
from herandhim.core.reflex import ReflexStore, run_reflex_checks
from herandhim.core.session_store import SessionStore
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.session_manager import SessionManager
from herandhim.web.app import create_app


def _mock_provider(reply_text: str = "อือ เค้าเข้าใจ"):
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

    def _cleanup_temp_home(self) -> None:
        from herandhim.core.storage import StorageManager
        from herandhim.web import app as web_app

        web_app._reset_agent()
        StorageManager.reset_for_tests()
        config.reset()
        config._HERANDHIM_BASE = self._prev_base
        try:
            self._tmp.cleanup()
        except OSError:
            pass


class TestEmotionalState51(unittest.TestCase, _TempHomeMixin):
    def setUp(self) -> None:
        self._init_temp_home()
        self.affect_dir = str(self.root / "context" / "affect")
        self.store = EmotionalState(self.affect_dir)

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_exponential_half_life_decay_and_persistence(self) -> None:
        t0 = 1_700_000_000.0
        self.store.apply_stimulus("hurt", 0.80, reason="broken promise", now=t0)
        # Half-life of hurt is 10h -> after 10h it halves to ~0.40
        vals_10h = self.store.decay(now=t0 + 10 * 3600.0)
        self.assertAlmostEqual(vals_10h["hurt"], 0.40, places=2)

        # Reload from disk preserves decayed state
        reloaded = EmotionalState(self.affect_dir)
        self.assertAlmostEqual(reloaded.decay(now=t0 + 10 * 3600.0)["hurt"], 0.40, places=2)

        # Warmth decays toward 0.35 baseline, not 0.0
        self.store.apply_stimulus("warmth", 0.40, now=t0 + 10 * 3600.0)
        vals_22h = self.store.decay(now=t0 + 22 * 3600.0)
        self.assertGreater(vals_22h["warmth"], EMOTION_BASELINES["warmth"])

    def test_residue_queue_is_bounded(self) -> None:
        t0 = 1_700_000_000.0
        for i in range(20):
            self.store.apply_stimulus("happy", 0.03, reason=f"msg-{i}", now=t0 + i)
        snap = self.store.snapshot(now=t0 + 25)
        self.assertLessEqual(len(snap["residue"]), 5)
        with open(os.path.join(self.affect_dir, "emotion_state.json"), "r", encoding="utf-8") as f:
            raw = json.load(f)
        self.assertLessEqual(len(raw["residue"]), MAX_RESIDUE_ITEMS)

    def test_apply_silence_only_grows_loneliness_when_close(self) -> None:
        t0 = 1_700_000_000.0
        v_stranger = self.store.apply_silence(48.0, stage="just_met", now=t0)
        self.assertEqual(v_stranger["lonely"], 0.0)

        v_dating = self.store.apply_silence(48.0, stage="dating", now=t0 + 60)
        self.assertGreaterEqual(v_dating["lonely"], 0.15)

    def test_turn_signal_distinguishes_external_venting_from_hurt(self) -> None:
        t0 = 1_700_000_000.0
        v_ext = self.store.apply_turn_signal(
            "negative", 0.85, distress_target="external", companion_emotion="hurt", now=t0,
        )
        self.assertEqual(v_ext["hurt"], 0.0)
        self.assertGreater(v_ext["warmth"], EMOTION_BASELINES["warmth"])

        v_comp = self.store.apply_turn_signal(
            "negative", 0.80, distress_target="companion", conflict_signal=True, now=t0 + 10,
        )
        self.assertGreater(v_comp["hurt"], 0.2)
        self.assertGreater(v_comp["annoyed"], 0.15)

    def test_apply_silence_is_idempotent_without_residue_spam(self) -> None:
        t0 = 1_700_000_000.0
        v1 = self.store.apply_silence(48.0, stage="dating", now=t0)
        res_count_1 = len(self.store.snapshot(now=t0)["residue"])
        v2 = self.store.apply_silence(48.0, stage="dating", now=t0 + 1)
        v3 = self.store.apply_silence(48.0, stage="dating", now=t0 + 2)
        res_count_3 = len(self.store.snapshot(now=t0 + 2)["residue"])

        self.assertAlmostEqual(v1["lonely"], v2["lonely"], places=3)
        self.assertAlmostEqual(v2["lonely"], v3["lonely"], places=3)
        self.assertEqual(res_count_1, res_count_3)


class TestBodyStateAndHints51(unittest.TestCase):
    def test_pure_body_state_circadian_fatigue_and_recovery(self) -> None:
        morning = compute_body_state(local_hour=9)
        late_night = compute_body_state(local_hour=3)
        marathon = compute_body_state(
            local_hour=22,
            conversation_minutes=140,
            recent_word_count=1800,
            emotional_load=0.8,
        )
        rested = compute_body_state(local_hour=15, absence_hours=6.0)

        self.assertGreater(morning.energy, late_night.energy)
        self.assertLessEqual(marathon.energy, 3)
        self.assertEqual(marathon.state_label in ("tired", "drained"), True)
        self.assertTrue(1 <= marathon.energy <= 10)
        self.assertTrue(1 <= marathon.temperature <= 9)
        self.assertTrue(0.0 <= marathon.exhaustion <= 1.0)
        self.assertGreaterEqual(rested.energy, 7)

    def test_influence_hints_and_neutral_directive_elision(self) -> None:
        steady_body = BodyState(energy=7, temperature=6, exhaustion=0.25, state_label="steady")
        neutral_hints = compute_influence_hints({"warmth": 0.35}, steady_body)
        self.assertEqual(neutral_hints.tone_bias, "neutral")
        self.assertEqual(
            format_physiology_directive(steady_body, neutral_hints, ("calm", 0.0), is_thai=True),
            "",
        )

        conflict_hints = compute_influence_hints({"hurt": 0.70, "annoyed": 0.50}, steady_body, conflict_status="rupture")
        self.assertEqual(conflict_hints.tone_bias, "guarded")
        self.assertLess(conflict_hints.suggested_length_multiplier, 0.75)
        self.assertGreater(conflict_hints.typing_pace_multiplier, 1.2)
        self.assertTrue(conflict_hints.selfie_expression_hint)

        tired_body = BodyState(energy=2, temperature=5, exhaustion=0.9, state_label="drained")
        tired_hints = compute_influence_hints({"warmth": 0.4}, tired_body)
        self.assertEqual(tired_hints.tone_bias, "tired")
        self.assertIn("sleepy", tired_hints.selfie_expression_hint)

    def test_humanize_pace_multiplier(self) -> None:
        fast = humanize.estimate_typing_seconds("สวัสดีจ้า ทำอะไรอยู่", pace_multiplier=0.7)
        slow = humanize.estimate_typing_seconds("สวัสดีจ้า ทำอะไรอยู่", pace_multiplier=1.8)
        self.assertTrue(0.6 <= fast <= 4.5)
        self.assertTrue(0.6 <= slow <= 4.5)
        self.assertGreaterEqual(slow, fast * 0.9)

        rd = humanize.reply_delay("hello world", pace_multiplier=1.6)
        self.assertTrue(0.0 < rd <= 9.0)


class TestSelfieExpressionWiring51(unittest.TestCase, _TempHomeMixin):
    def setUp(self) -> None:
        self._init_temp_home()
        config._configs[config._tenant_key()] = {
            "agent": {"language": "th"},
            "selfie": {"enabled": True},
        }
        affect_dir = str(self.root / "context" / "affect")
        EmotionalState(affect_dir).apply_stimulus("hurt", 0.75, reason="ignored")

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_take_selfie_injects_expression_hint(self) -> None:
        captured: dict[str, str] = {}

        class _FakeAlbum:
            def primary_reference(self):
                return None

            def add(self, src, **kwargs):
                return src

            def cleanup(self):
                pass

        class _FakeGen:
            model = "seedream-test"

            def generate_and_download(self, prompt, **kwargs):
                captured["prompt"] = prompt
                p = os.path.join(kwargs["output_dir"], "shot.jpg")
                with open(p, "wb") as f:
                    f.write(b"fakejpeg")
                return [p]

        ctx_app = self.root / "context" / "persona" / "appearance.md"
        ctx_app.parent.mkdir(parents=True, exist_ok=True)
        ctx_app.write_text("young woman wearing a knit sweater", encoding="utf-8")

        res = selfie_mod.take_selfie(
            use_reference=False,
            generator=_FakeGen(),
            album=_FakeAlbum(),
        )
        self.assertIn("pout", captured["prompt"])
        self.assertTrue(res.prompt)

    def test_selfie_expression_reads_active_conflict_even_when_hurt_low(self) -> None:
        affect_dir = str(self.root / "context" / "affect")
        rel_dir = str(self.root / "context" / "relationship")
        EmotionalState(affect_dir).soothe_conflict()
        # Reset hurt to 0.1 (below 0.45) while conflict is active in ConflictStore
        EmotionalState(affect_dir).apply_stimulus("hurt", -1.0, reason="reset")
        ConflictStore(rel_dir).trigger_rupture(
            "forgotten_date", "ลืมวันนัด", 2, stage="dating", sensitivity="realistic", intensity=0.8,
        )
        hint = selfie_mod._resolve_physiology_expression()
        self.assertIn("pout", hint)


class TestSidecarPhase5Fields(unittest.TestCase):
    def test_parse_phase5_fields_and_backcompat(self) -> None:
        parsed = TurnSidecar.parse(json.dumps({
            "sentiment": "negative",
            "intensity": 0.75,
            "topic": "promise",
            "summary": "User forgot our call",
            "follow_up": True,
            "distress_target": "companion",
            "conflict_signal": True,
            "conflict_reason": "ลืมโทรตามที่นัดไว้",
            "conflict_severity": 2,
            "repair_signal": False,
            "companion_emotion": "hurt",
        }))
        self.assertEqual(parsed.conflict_reason, "ลืมโทรตามที่นัดไว้")
        self.assertEqual(parsed.conflict_severity, 2)
        self.assertFalse(parsed.repair_signal)
        self.assertEqual(parsed.companion_emotion, "hurt")

        # Backward compatibility when Phase 5 keys are omitted
        minimal = TurnSidecar.parse(json.dumps({"sentiment": "positive", "intensity": 0.5}))
        self.assertEqual(minimal.conflict_severity, 0)
        self.assertEqual(minimal.conflict_reason, "")
        self.assertFalse(minimal.repair_signal)
        self.assertEqual(minimal.companion_emotion, "")


class TestConflictStoreAndGuards52(unittest.TestCase, _TempHomeMixin):
    def setUp(self) -> None:
        self._init_temp_home()
        self.affect_dir = str(self.root / "context" / "affect")
        self.rel_dir = str(self.root / "context" / "relationship")
        self.conflict = ConflictStore(self.rel_dir)
        self.rel = RelationshipStore(self.affect_dir, start_mode="dating")

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_anti_toxic_guardrails(self) -> None:
        # 1. Blocked in just_met
        self.assertFalse(
            self.conflict.trigger_rupture(
                "late_reply", "didn't text back", 2,
                stage="just_met", sensitivity="sensitive", intensity=0.9,
            )
        )
        # 2. Blocked in crisis
        self.assertFalse(
            self.conflict.trigger_rupture(
                "harsh_words", "snapped", 2,
                stage="dating", sensitivity="sensitive", intensity=0.9, crisis_active=True,
            )
        )
        # 3. Blocked when user in high distress
        self.assertFalse(
            self.conflict.trigger_rupture(
                "harsh_words", "snapped", 2,
                stage="dating", sensitivity="sensitive", intensity=0.9, user_high_distress=True,
            )
        )
        # 4. Gentle ignores mild severity-1 / low-intensity irritation
        self.assertFalse(
            self.conflict.trigger_rupture(
                "short_reply", "brief reply", 1,
                stage="dating", sensitivity="gentle", intensity=0.45,
            )
        )

    def test_full_three_stage_cycle_repair_bonus_and_lesson(self) -> None:
        t0 = 1_700_000_000.0
        ok = self.conflict.trigger_rupture(
            "broken_promise",
            "ลืมโทรหาตามที่สัญญาไว้",
            2,
            stage="dating",
            sensitivity="realistic",
            intensity=0.75,
            now=t0,
        )
        self.assertTrue(ok)
        self.assertTrue(self.conflict.is_active(now=t0 + 10))
        directive = self.conflict.build_conflict_directive(is_thai=True, now=t0 + 10)
        self.assertIn("ห้ามด่าหยาบ", directive)

        # Turn without apology -> Rupture transitions to Tension
        step1 = self.conflict.advance_turn(repair_signal=False, now=t0 + 60)
        self.assertEqual(step1["status"], "tension")
        self.assertFalse(step1["resolved"])

        # Severity 2 takes 2 repair turns: repairing -> resolved
        step2 = self.conflict.advance_turn(repair_signal=True, now=t0 + 120)
        self.assertEqual(step2["status"], "repairing")
        self.assertFalse(step2["resolved"])

        before_rel = self.rel.get_all()
        step3 = self.conflict.advance_turn(repair_signal=True, now=t0 + 180)
        self.assertTrue(step3["resolved"])
        self.assertFalse(self.conflict.is_active(now=t0 + 200))

        self.rel.apply_repair_bonus(
            trust_delta=step3["trust_bonus"],
            understanding_delta=step3["understanding_bonus"],
        )
        after_rel = self.rel.get_all()
        self.assertGreater(after_rel["trust"], before_rel["trust"])
        self.assertGreater(after_rel["understanding"], before_rel["understanding"])

        # Lesson dedup blocks re-triggering identical topic within 24h
        self.assertFalse(
            self.conflict.trigger_rupture(
                "broken_promise",
                "ลืมโทรอีกแล้ว",
                2,
                stage="dating",
                sensitivity="realistic",
                intensity=0.8,
                now=t0 + 3600,
            )
        )

    def test_cooldown_and_absence_trigger(self) -> None:
        t0 = 1_700_000_000.0
        self.assertTrue(
            self.conflict.check_absence_trigger(
                52.0, stage="dating", sensitivity="realistic", now=t0,
            )
        )
        self.assertTrue(self.conflict.is_active(sensitivity="realistic", now=t0 + 3600))
        # Cools down automatically after realistic cooldown (12h)
        self.assertFalse(self.conflict.is_active(sensitivity="realistic", now=t0 + 13 * 3600.0))

    def test_gentle_absence_trigger_works_with_capped_severity(self) -> None:
        t0 = 1_700_000_000.0
        # Below gentle threshold (96h) -> False
        self.assertFalse(
            self.conflict.check_absence_trigger(72.0, stage="dating", sensitivity="gentle", now=t0)
        )
        # >= 96h -> True, severity capped at 1
        self.assertTrue(
            self.conflict.check_absence_trigger(100.0, stage="dating", sensitivity="gentle", now=t0)
        )
        state = self.conflict.get_state(sensitivity="gentle", now=t0 + 10)
        self.assertEqual(state["status"], "rupture")
        self.assertEqual(state["severity"], 1)


class TestReflexStoreAndAgentPriority(unittest.TestCase, _TempHomeMixin):
    def setUp(self) -> None:
        self._init_temp_home()
        config._configs[config._tenant_key()] = {
            "agent": {"language": "th"},
            "user": {"userCountry": "TH"},
            "relationship": {"startMode": "dating", "conflictSensitivity": "realistic"},
        }
        mem_dir = str(self.root / "context" / "memory")
        os.makedirs(mem_dir, exist_ok=True)
        soul_dir = self.root / "context" / "soul"
        soul_dir.mkdir(parents=True, exist_ok=True)
        (soul_dir / "SOUL.md").write_text("เธอเป็นแฟนสาวชาวไทยที่อบอุ่น", encoding="utf-8")

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_reflex_diary_thresholds_cooldown_and_single_delivery(self) -> None:
        t0 = 1_700_000_000.0
        affect_dir = str(self.root / "context" / "affect")
        reflex = ReflexStore(affect_dir)

        # Below threshold or just_met -> None
        self.assertIsNone(
            reflex.evaluate_reflexes({"lonely": 0.7}, hours_silent=50.0, stage="just_met", now=t0)
        )
        self.assertIsNone(
            reflex.evaluate_reflexes({"lonely": 0.2}, hours_silent=50.0, stage="dating", now=t0)
        )

        # Crosses loneliness + 48h silence threshold -> silent diary recorded
        entry = reflex.evaluate_reflexes({"lonely": 0.65}, hours_silent=52.0, stage="dating", is_thai=True, now=t0)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.trigger, "loneliness_diary")
        self.assertFalse(entry.delivered)

        # Cooldown prevents duplicate within 48h
        self.assertIsNone(
            reflex.evaluate_reflexes({"lonely": 0.75}, hours_silent=60.0, stage="dating", now=t0 + 3600.0)
        )

        # Pending entry injects once in Agent volatile context and marks delivered on reply
        agent = Agent(
            provider=_mock_provider("คิดถึงเหมือนกันนะ"),
            memory_dir=str(self.root / "context" / "memory"),
            soul_path=str(self.root / "context" / "soul"),
            skills_dirs=[],
        )
        agent.messages.append({"role": "user", "content": "กลับมาแล้ว"})
        vol = agent._build_volatile_context()
        self.assertIn("ความคิดเงียบๆ ในใจ", vol)
        agent._finalize_reply("กลับมาแล้ว", _mock_provider().chat.return_value.choices[0].message, set())
        self.assertIsNone(agent.memory.reflex.peek_pending_diary())
        agent._bg_executor.shutdown(wait=True)

    def test_run_reflex_checks_with_real_session_manager(self) -> None:
        agent = Agent(
            provider=_mock_provider("แอบคิดถึงเหมือนกันนะ"),
            memory_dir=str(self.root / "context" / "memory"),
            soul_path=str(self.root / "context" / "soul"),
            skills_dirs=[],
        )
        agent._last_activity_ts = time.time() - 52 * 3600.0
        sm = SessionManager(lambda sid: agent)
        sm.get_or_create("line:U_idle_1")

        created = asyncio.run(run_reflex_checks(sm, provider=None))
        self.assertEqual(created, 1)
        pending = agent.memory.reflex.peek_pending_diary()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["trigger"], "loneliness_diary")

    def test_persistent_agent_restores_last_activity_ts(self) -> None:
        store = SessionStore(str(self.root / "sessions"))
        old_dt = (datetime.now() - timedelta(hours=55)).replace(microsecond=0)
        store.save(
            "line:U_restored",
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "ฝันดีนะ", "_ts": old_dt.isoformat()},
                {"role": "assistant", "content": "ฝันดีเหมือนกันน้า", "_ts": old_dt.isoformat()},
            ],
        )
        pa = PersistentAgent(
            provider=_mock_provider(),
            store=store,
            session_id="line:U_restored",
            memory_dir=str(self.root / "context" / "memory"),
            soul_path=str(self.root / "context" / "soul"),
            skills_dirs=[],
        )
        hours_since = (time.time() - pa._last_activity_ts) / 3600.0
        self.assertGreaterEqual(hours_since, 54.0)

    def test_volatile_priority_override_conflict_suppressed_by_distress_and_crisis(self) -> None:
        agent = Agent(
            provider=_mock_provider("อยู่ข้างๆ เสมอนะ"),
            memory_dir=str(self.root / "context" / "memory"),
            soul_path=str(self.root / "context" / "soul"),
            skills_dirs=[],
        )
        agent.memory.conflict.trigger_rupture(
            "forgotten_call", "ลืมโทร", 2, stage="dating", sensitivity="realistic", intensity=0.8,
        )

        # Normal turn: active conflict directive is present
        agent.messages.append({"role": "user", "content": "ทำไรอยู่"})
        vol_conflict = agent._build_volatile_context()
        self.assertIn("ลืมโทร", vol_conflict)

        # High user distress overrides conflict
        agent.messages.append({"role": "user", "content": "วันนี้เหนื่อยกับชีวิตมาก ไม่ไหวแล้ว ร้องไห้ทั้งวัน"})
        vol_distress = agent._build_volatile_context()
        self.assertNotIn("ลืมโทร", vol_distress)
        self.assertIn("กำลังเครียดหรือทุกข์ใจ", vol_distress)

        # Crisis overrides everything including conflict
        agent.messages.append({"role": "user", "content": "ไม่อยากอยู่แล้ว อยากตาย"})
        vol_crisis = agent._build_volatile_context()
        self.assertNotIn("ลืมโทร", vol_crisis)
        self.assertIn("1323", vol_crisis)

    def test_agent_return_from_silence_and_end_to_end_affect_single_llm_call(self) -> None:
        sidecar_rupture = json.dumps({
            "sentiment": "negative",
            "intensity": 0.85,
            "topic": "promise",
            "summary": "User broke promise",
            "follow_up": True,
            "distress_target": "companion",
            "conflict_signal": True,
            "conflict_reason": "ผิดนัดไม่ยอมบอก",
            "conflict_severity": 2,
            "repair_signal": False,
            "companion_emotion": "hurt",
        })
        sidecar_repair = json.dumps({
            "sentiment": "positive",
            "intensity": 0.70,
            "topic": "promise",
            "summary": "User apologized warmly",
            "follow_up": False,
            "distress_target": "none",
            "conflict_signal": False,
            "repair_signal": True,
            "companion_emotion": "warmth",
        })

        prov = _mock_provider(sidecar_rupture)
        agent = Agent(
            provider=prov,
            memory_dir=str(self.root / "context" / "memory"),
            soul_path=str(self.root / "context" / "soul"),
            skills_dirs=[],
        )

        # Crisis message on return from long silence must NEVER trigger an absence pout
        agent._absence_hours = 60.0
        agent._record_return_from_silence("ไม่อยากอยู่แล้ว อยากตาย")
        self.assertFalse(agent.memory.conflict.is_active())

        # Normal message on return from 60h silence triggers loneliness + mild silence pout
        agent._record_return_from_silence("กลับมาแล้วนะ")
        self.assertTrue(agent.memory.conflict.is_active())
        self.assertGreaterEqual(agent.memory.emotion_state.decay()["lonely"], 0.45)

        # Clear conflict & test full post-turn _do_affect_analysis uses ONE LLM call only
        agent.memory.conflict.advance_turn(repair_signal=True)
        prov.chat.reset_mock()
        agent._do_affect_analysis("ขอโทษไม่ว่างจริงๆ เลยไม่ได้บอก", "ไม่เป็นไร แต่คราวหน้าบอกกันหน่อยนะ")
        # Exactly 1 LLM call (TurnSidecar), ZERO extra calls for reflex or emotion
        self.assertEqual(prov.chat.call_count, 1)
        self.assertTrue(agent.memory.conflict.is_active())

        # Resolve with repair sidecar turn
        prov.chat.return_value.choices[0].message.content = sidecar_repair
        agent._do_affect_analysis("ขอโทษนะ คราวหน้าไม่ลืมแล้ว", "อือ โอเค")
        agent._do_affect_analysis("สัญญาเลย", "งั้นดีกันนะ")
        self.assertFalse(agent.memory.conflict.is_active())


class TestConfigAndValidation52(unittest.TestCase, _TempHomeMixin):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_config_conflict_sensitivity_and_web_validation(self) -> None:
        self.assertEqual(config.conflict_sensitivity(), "realistic")

        client = TestClient(create_app(_mock_provider()))
        bad = client.post("/api/config", json={"patch": {"relationship": {"conflictSensitivity": "toxic"}}})
        self.assertEqual(bad.status_code, 400)

        good = client.post("/api/config", json={"patch": {"relationship": {"conflictSensitivity": "gentle"}}})
        self.assertEqual(good.status_code, 200)
        self.assertEqual(config.conflict_sensitivity(), "gentle")


if __name__ == "__main__":
    unittest.main()
