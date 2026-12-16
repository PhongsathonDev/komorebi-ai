"""Unit & integration tests for Phase 7 (Deep Understanding & Narrative Memory, 7.1 - 7.3)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from herandhim import config
from herandhim.core.agent import Agent
from herandhim.core.attunement import (
    ADDRESS_COOLDOWN_HOURS,
    ATTUNEMENT_CATEGORIES,
    AttunementStore,
    infer_current_read,
    verify_verbatim_quote,
)
from herandhim.core.memory.manager import MemoryManager
from herandhim.core.memory.milestones import build_crystallization_seed
from herandhim.core.memory.narrative_arcs import (
    MAX_OPEN_ARCS,
    NarrativeArcStore,
    VOLATILE_MAX_TOKENS,
)
from herandhim.core.memory.soul_crystallization import (
    MIN_RESONANCE_TO_CRYSTALLIZE,
    REVIEW_MIN_HOURS,
    REVIEW_MIN_TURNS,
    SoulCrystallizationStore,
)
from herandhim.core.turn_sidecar import TurnSidecar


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

    def _cleanup_temp_home(self) -> None:
        from herandhim.core.storage import StorageManager

        StorageManager.reset_for_tests()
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


# ── 7.1 Attunement ───────────────────────────────────────────────────────────


class TestAttunement71(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_verbatim_quote_verification_rejects_hallucinations(self) -> None:
        user_msg = "วันนี้   เหนื่อยมากเลย ไม่อยากทำอะไรแล้ว"
        self.assertTrue(verify_verbatim_quote("เหนื่อยมากเลย", user_msg))
        self.assertTrue(verify_verbatim_quote("วันนี้ เหนื่อยมากเลย", user_msg))
        self.assertFalse(verify_verbatim_quote("ฉันรู้สึกท้อแท้ใจ", user_msg))
        self.assertFalse(verify_verbatim_quote("ว", user_msg))
        self.assertFalse(verify_verbatim_quote("", user_msg))

    def test_current_read_and_heuristic_fallback(self) -> None:
        store = AttunementStore(str(self.root / "affect"))
        parsed = TurnSidecar.parse(json.dumps({"sentiment": "neutral"}))
        res = store.apply_sidecar(parsed, "เหนื่อยมากวันนี้ งานเยอะสุดๆ", now_ts=1000.0)
        self.assertEqual(res["current_read"]["tone"], "vulnerable")
        self.assertEqual(res["current_read"]["direction"], "seeking_comfort")

        read = infer_current_read("555 ขำไม่ไหวแล้ว")
        self.assertEqual(read["tone"], "playful")
        self.assertEqual(read["direction"], "bantering")

    def test_maturity_lifecycle_all_categories_and_cooldown(self) -> None:
        store = AttunementStore(str(self.root / "affect"))
        t0 = 10_000.0

        # Non-verbatim quote must be rejected
        rejected = store.record_observation(
            "tone", "soft_venting", "Likes gentle reassurance when tired",
            "paraphrased quote not in message", "วันนี้เหนื่อยจังเลย",
            now_ts=t0,
        )
        self.assertIsNone(rejected)

        # Register observations across all 5 categories
        for idx, cat in enumerate(ATTUNEMENT_CATEGORIES):
            msg = f"evidence phrase {cat} number {idx}"
            p = store.record_observation(
                cat, f"pref_{cat}", f"Pattern for {cat}",
                f"evidence phrase {cat}", msg,
                now_ts=t0 + idx,
            )
            self.assertIsNotNone(p)
            self.assertEqual(p.maturity, "immature")

        # Immature patterns must NOT be surfaced in directive
        d0, ids0 = store.build_attunement_directive(is_thai=True, now_ts=t0 + 10)
        self.assertEqual(ids0, [])

        # Progress 'tone:pref_tone' to forming (>=3) then known (>=10)
        for step in range(2, 4):
            p = store.record_observation(
                "tone", "pref_tone", "Prefers warm validation before advice",
                "evidence phrase tone", "my evidence phrase tone today",
                now_ts=t0 + step * 10,
            )
        self.assertEqual(p.maturity, "forming")

        for step in range(4, 11):
            p = store.record_observation(
                "tone", "pref_tone", "Prefers warm validation before advice",
                "evidence phrase tone", "still my evidence phrase tone",
                now_ts=t0 + step * 10,
            )
        self.assertEqual(p.maturity, "known")
        self.assertEqual(p.evidence_count, 10)

        # Directive surfaces known pattern, then 6h cooldown suppresses it
        d1, ids1 = store.build_attunement_directive(is_thai=True, now_ts=t0 + 200)
        self.assertIn("tone:pref_tone", ids1)
        self.assertIn("Prefers warm validation", d1)
        store.mark_addressed(ids1, now_ts=t0 + 200)

        d2, ids2 = store.build_attunement_directive(is_thai=True, now_ts=t0 + 200 + 3600)
        self.assertNotIn("tone:pref_tone", ids2)

        after_cd = t0 + 200 + (ADDRESS_COOLDOWN_HOURS * 3600) + 5
        d3, ids3 = store.build_attunement_directive(is_thai=True, now_ts=after_cd)
        self.assertIn("tone:pref_tone", ids3)

        # Falsification via contradictions removes from addressable set
        for c_i in range(3):
            store.record_observation(
                "tone", "pref_tone", "Prefers warm validation before advice",
                "just give me bullets", "no, just give me bullets directly",
                contradicts=True,
                now_ts=after_cd + c_i + 1,
            )
        pats = store.get_patterns(maturity="falsified")
        self.assertEqual([x.id for x in pats], ["tone:pref_tone"])
        _, ids4 = store.build_attunement_directive(is_thai=True, now_ts=after_cd + 100_000)
        self.assertNotIn("tone:pref_tone", ids4)

        # Reload persistence
        reloaded = AttunementStore(str(self.root / "affect"))
        self.assertEqual(len(reloaded.get_patterns(maturity="falsified")), 1)


# ── 7.2 Narrative Memory Arcs ────────────────────────────────────────────────


class TestNarrativeArcs72(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_open_update_close_cap_and_mini_arc_schema(self) -> None:
        store = NarrativeArcStore(str(self.root / "memory"))
        now = datetime(2026, 12, 16, 10, 0, 0)

        a1 = store.open_arc("เตรียมสัมภาษณ์งานบริษัท A", owner="user", stage_note="กำลังเตรียมพอร์ต", now=now)
        # Deduplication on same title
        a1_dup = store.open_arc("  เตรียมสัมภาษณ์งานบริษัท A ", owner="user", stage_note="ซ้อมตอบคำถาม", now=now)
        self.assertEqual(a1.id, a1_dup.id)
        self.assertEqual(len(store.list_open()), 1)

        # MiniArc schema interoperability
        mini = a1_dup.to_mini_arc_dict()
        self.assertEqual(mini["title"], "เตรียมสัมภาษณ์งานบริษัท A")
        self.assertEqual(mini["owner"], "user")
        self.assertEqual(mini["status"], "open")

        # Update & close
        updated = store.update_arc(a1.id, "ผ่านรอบแรกแล้ว รอรอบไฟนอล", now=now + timedelta(hours=4))
        self.assertIsNotNone(updated)
        self.assertGreaterEqual(len(updated.events), 2)

        closed = store.close_arc(a1.id, "ได้ offer แล้ว!", now=now + timedelta(days=1))
        self.assertEqual(closed.status, "closed")
        self.assertEqual(closed.outcome, "ได้ offer แล้ว!")

        # Open cap closes oldest when > MAX_OPEN_ARCS
        for i in range(MAX_OPEN_ARCS + 2):
            store.open_arc(f"Project {i}", owner="user", stage_note=f"step {i}", now=now + timedelta(minutes=i))
        self.assertEqual(len(store.list_open()), MAX_OPEN_ARCS)

    def test_volatile_token_budget_and_one_time_celebration(self) -> None:
        store = NarrativeArcStore(str(self.root / "memory"))
        now = datetime(2026, 12, 16, 12, 0, 0)

        for i in range(4):
            store.open_arc(
                f"Long storyline title number {i} with lots of descriptive detail to test truncation",
                stage_note="very long ongoing status note about interviews and deadlines and preparations",
                now=now,
            )
        c_arc = store.open_arc("สอบใบขับขี่", stage_note="นัดสอบปฏิบัติ", now=now)
        store.close_arc(c_arc.id, "สอบผ่านฉลุยรอบเดียว", now=now)

        summary, celeb_ids = store.format_for_volatile(is_thai=True, max_tokens=VOLATILE_MAX_TOKENS, now=now)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), VOLATILE_MAX_TOKENS * 4)
        self.assertEqual(celeb_ids, [c_arc.id])

        store.mark_celebrated(celeb_ids)
        summary2, celeb_ids2 = store.format_for_volatile(is_thai=True, max_tokens=VOLATILE_MAX_TOKENS, now=now)
        self.assertEqual(celeb_ids2, [])
        self.assertNotIn("สอบผ่านฉลุย", summary2)

        # Proactive candidates available for open arcs
        cands = store.get_proactive_candidates()
        self.assertTrue(len(cands) > 0)
        self.assertEqual(cands[0]["source"], "narrative_arc")


# ── 7.3 Soul Crystallization ─────────────────────────────────────────────────


class TestSoulCrystallization73(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_queue_periodic_review_and_soft_revoke(self) -> None:
        store = SoulCrystallizationStore(str(self.root / "relationship"))
        t0 = 100_000.0

        # Queueing must NOT crystallize immediately
        store.queue_candidate("แชร์เรื่องความกลัวในใจครั้งแรก", "สร้างความเชื่อใจลึกซึ้ง", 0.90)
        store.queue_candidate("คุยเรื่องกาแฟตอนเช้า", "บทสนทนาทั่วไป", 0.30)
        self.assertEqual(len(store.list_active()), 0)
        self.assertEqual(len(store.list_candidates()), 2)
        self.assertFalse(store.should_run_review(now_ts=t0))

        # After REVIEW_MIN_TURNS, review pass promotes only >= threshold
        for _ in range(REVIEW_MIN_TURNS):
            store.record_turn()
        self.assertTrue(store.should_run_review(now_ts=t0))

        promoted = store.run_review_pass(now_ts=t0)
        self.assertEqual(len(promoted), 1)
        self.assertGreaterEqual(promoted[0].resonance, MIN_RESONANCE_TO_CRYSTALLIZE)
        self.assertEqual(len(store.list_candidates()), 0)

        # Time-based cadence check
        store.queue_candidate("คืนดีกันหลังงอนหนัก", "เรียนรู้วิธีเข้าใจกันมากขึ้น", 0.85)
        self.assertFalse(store.should_run_review(now_ts=t0 + 60))
        self.assertTrue(store.should_run_review(now_ts=t0 + REVIEW_MIN_HOURS * 3600 + 10))

        # LLM review pass option
        llm = _mock_provider(json.dumps({
            "keep": [{
                "id": store.list_candidates()[0].id,
                "moment": "คืนดีกันหลังงอนหนัก",
                "why_it_matters": "เรียนรู้วิธีเข้าใจกันมากขึ้น",
                "resonance": 0.88,
            }]
        }))
        promoted_llm = store.run_review_pass(provider=llm, now_ts=t0 + REVIEW_MIN_HOURS * 3600 + 10)
        self.assertEqual(len(promoted_llm), 1)

        # Static prefix formatting contains active highlights
        prefix = store.format_static_prefix(is_thai=True)
        self.assertIn("แชร์เรื่องความกลัวในใจครั้งแรก", prefix)
        self.assertIn("คืนดีกันหลังงอนหนัก", prefix)

        # Soft revoke keeps history, excludes from static prefix
        target_id = promoted[0].id
        self.assertTrue(store.revoke(target_id, reason="user requested forget"))
        self.assertEqual(len(store.list_active()), 1)
        all_crystals = store.list_all()
        self.assertEqual(len(all_crystals), 2)
        revoked = [c for c in all_crystals if c.id == target_id][0]
        self.assertEqual(revoked.status, "revoked")
        self.assertEqual(revoked.revoke_reason, "user requested forget")
        prefix_after = store.format_static_prefix(is_thai=True)
        self.assertNotIn("แชร์เรื่องความกลัวในใจครั้งแรก", prefix_after)

    def test_milestone_seed_mapping(self) -> None:
        seed = build_crystallization_seed("official_dating", is_thai=True)
        self.assertIsNotNone(seed)
        self.assertGreaterEqual(seed[2], 0.9)
        self.assertIsNone(build_crystallization_seed("unknown_milestone"))


# ── End-to-End Sidecar & Agent Wiring ────────────────────────────────────────


class TestPhase7AgentWiring(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()
        self._write_cfg({
            "agent": {"language": "th"},
            "companion": {"companionName": "มะลิ", "userName": "ต้น"},
        })

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_sidecar_backcompat_and_phase7_fields(self) -> None:
        # Legacy Phase 3-6 JSON still parses identically
        legacy = TurnSidecar.parse(json.dumps({
            "sentiment": "positive",
            "intensity": 0.7,
            "topic": "coffee",
            "summary": "Talked about iced latte",
            "follow_up": False,
        }))
        self.assertEqual(legacy.current_read, {})
        self.assertEqual(legacy.attunement_observations, [])
        self.assertEqual(legacy.narrative_arc, {})
        self.assertEqual(legacy.crystallization_candidate, {})

        # Full Phase 7 JSON
        full = TurnSidecar.parse(json.dumps({
            "sentiment": "positive",
            "intensity": 0.85,
            "topic": "interview",
            "summary": "User passed final interview",
            "current_read": {
                "tone": "excited",
                "cadence": "steady",
                "emotion": "relieved",
                "direction": "sharing_news",
            },
            "attunement_observations": [
                {
                    "category": "response_shape",
                    "key": "loves_concise_hype",
                    "description": "Responds well to enthusiastic short reactions",
                    "evidence_quote": "ผ่านสัมภาษณ์แล้ว",
                    "contradicts": False,
                },
                {
                    "category": "invalid_category",
                    "key": "bad",
                    "description": "should drop",
                    "evidence_quote": "x",
                },
            ],
            "narrative_arc": {
                "action": "close",
                "owner": "user",
                "title": "เตรียมสัมภาษณ์งาน",
                "note": "ประกาศผลวันนี้",
                "outcome": "ผ่านสัมภาษณ์แล้ว!",
            },
            "crystallization_candidate": {
                "moment": "ฉลองผ่านสัมภาษณ์งานสำคัญด้วยกัน",
                "why_it_matters": "อยู่ให้กำลังใจกันมาตลอดช่วงที่ลุ้นหนัก",
                "resonance": 0.88,
            },
        }))
        self.assertEqual(full.current_read["tone"], "excited")
        self.assertEqual(len(full.attunement_observations), 1)
        self.assertEqual(full.narrative_arc["action"], "close")
        self.assertEqual(full.crystallization_candidate["resonance"], 0.88)

    def test_agent_wiring_static_prefix_volatile_and_compaction_survival(self) -> None:
        # Pre-seed an active crystal and verify it lands in Static Prefix
        ctx_dir = self.root / "context"
        mem = MemoryManager(str(ctx_dir / "memory"))
        crystal = mem.soul_crystals.crystallize_direct(
            "ตกลงเป็นแฟนกันคืนวันศุกร์",
            "จุดเริ่มต้นความสัมพันธ์อย่างเป็นทางการ",
            resonance=0.95,
        )
        self.assertIsNotNone(crystal)

        provider = _mock_provider(json.dumps({
            "sentiment": "positive",
            "intensity": 0.8,
            "topic": "work",
            "summary": "User opened a big project arc",
            "current_read": {
                "tone": "warm",
                "cadence": "steady",
                "emotion": "motivated",
                "direction": "sharing_news",
            },
            "attunement_observations": [{
                "category": "topic_affinity",
                "key": "enjoys_coding_chats",
                "description": "Enjoys sharing coding milestones",
                "evidence_quote": "เริ่มโปรเจกต์ใหม่แล้วนะ",
                "contradicts": False,
            }],
            "narrative_arc": {
                "action": "open",
                "owner": "user",
                "title": "ทำโปรเจกต์ใหม่",
                "note": "เพิ่งวางโครงสร้างวันแรก",
                "outcome": "",
            },
            "crystallization_candidate": {
                "moment": "สัญญากันว่าจะคอยเชียร์โปรเจกต์นี้ไปด้วยกัน",
                "why_it_matters": "ตั้งเป้าหมายร่วมใจกัน",
                "resonance": 0.82,
            },
        }))

        agent = Agent(
            provider=provider,
            memory_dir=str(ctx_dir / "memory"),
            soul_path=str(ctx_dir / "soul"),
            persona_path=str(ctx_dir / "persona"),
            auto_compaction=False,
        )
        self.assertIn("ตกลงเป็นแฟนกันคืนวันศุกร์", agent.messages[0]["content"])

        # Promote attunement pattern to forming (3 observations) and run sidecar
        for _ in range(2):
            agent.memory.attunement.record_observation(
                "topic_affinity", "enjoys_coding_chats",
                "Enjoys sharing coding milestones",
                "เริ่มโปรเจกต์ใหม่แล้วนะ", "วันนี้เริ่มโปรเจกต์ใหม่แล้วนะ",
            )
        agent._do_affect_analysis("วันนี้เริ่มโปรเจกต์ใหม่แล้วนะ", "เย้ สู้ๆ นะ")

        # Volatile context injects both Attunement and Narrative Arcs
        agent.messages.append({"role": "user", "content": "ทักทายตอนเย็น"})
        pruned = agent._get_pruned_messages()
        volatile_text = "\n".join(
            m["content"] for m in pruned if m["role"] == "system" and m is not agent.messages[0]
        )
        self.assertIn("การอ่านใจและความเข้าใจนิสัย", volatile_text)
        self.assertIn("ทำโปรเจกต์ใหม่", volatile_text)

        # Crisis override suppresses Attunement & Narrative Arcs
        agent.messages.append({"role": "user", "content": "ไม่อยากมีชีวิตอยู่แล้ว อยากตาย"})
        pruned_crisis = agent._get_pruned_messages()
        crisis_volatile = "\n".join(
            m["content"] for m in pruned_crisis if m["role"] == "system" and m is not agent.messages[0]
        )
        self.assertNotIn("การอ่านใจและความเข้าใจนิสัย", crisis_volatile)
        self.assertNotIn("ทำโปรเจกต์ใหม่", crisis_volatile)

        # Finalize reply triggers address cooldown on pending attunement IDs
        agent.messages.pop()  # remove crisis msg
        agent._get_pruned_messages()
        self.assertTrue(len(agent._pending_attunement_ids) > 0)
        dummy_msg = MagicMock(model_dump=lambda: {"role": "assistant", "content": "สู้ๆ นะ"})
        agent._finalize_reply("ทักทายตอนเย็น", dummy_msg, set())
        agent._bg_executor.shutdown(wait=True)
        self.assertEqual(agent._pending_attunement_ids, [])
        self.assertEqual(
            agent.memory.attunement.get_addressable_patterns(limit=5),
            [],
        )

        # Soul crystal survives chat compaction (and review pass updates static prompt)
        for _ in range(REVIEW_MIN_TURNS):
            agent.memory.soul_crystals.record_turn()
        if len(agent.memory.soul_crystals.list_active()) < 2:
            promoted = agent.memory.soul_crystals.run_review_pass(force=False)
            self.assertEqual(len(promoted), 1)
            agent._refresh_static_system_prompt()
        self.assertIn("สัญญากันว่าจะคอยเชียร์โปรเจกต์นี้ไปด้วยกัน", agent.messages[0]["content"])

        # Add enough messages and compact -> static prefix crystal remains intact
        for i in range(8):
            agent.messages.append({"role": "user", "content": f"msg {i}"})
            agent.messages.append({"role": "assistant", "content": f"reply {i}"})
        provider.chat.return_value.choices[0].message.content = "## Relationship thread\nGood\n## Do-not-lose\nKeep"
        agent.compact()
        self.assertIn("ตกลงเป็นแฟนกันคืนวันศุกร์", agent.messages[0]["content"])
        self.assertIn("สัญญากันว่าจะคอยเชียร์โปรเจกต์นี้ไปด้วยกัน", agent.messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
