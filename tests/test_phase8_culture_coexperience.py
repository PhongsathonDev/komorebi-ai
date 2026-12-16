"""Unit & integration tests for Phase 8 (Couple Culture, Co-Experience, Throwback & Surprises, 8.1 - 8.4)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from herandhim import config
from herandhim.channels.line_bot import LineBot
from herandhim.core import proactive_state, thought_of_you, tts
from herandhim.core.agent import Agent
from herandhim.core.co_experience import CoExperienceStore
from herandhim.core.image_gen.photo_album import PhotoAlbum
from herandhim.core.memory.couple_culture import CoupleCultureStore, parse_weekdays
from herandhim.core.personal_dates import PersonalDates
from herandhim.core.turn_sidecar import TurnSidecar
from herandhim.scheduler.proactive import (
    ProactiveCandidate,
    ProactiveMessenger,
    evaluate_hard_gates,
)
from herandhim.scheduler.wishlist import WishlistManager
from herandhim.session_manager import SessionManager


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


# ── 8.1 Micro Follow-up Engine ──────────────────────────────────────────────


class TestMicroFollowup81(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()
        self._write_cfg({"agent": {"language": "th"}})

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_personal_dates_ephemeral_followup_due_and_upcoming_exclusion(self) -> None:
        pd = PersonalDates()
        now = datetime(2026, 12, 16, 14, 0, 0)
        # Legacy-style birthday without new keys still loads cleanly
        legacy = pd.add("2026-12-20", "วันเกิดแฟน", recurring=True)
        self.assertEqual(legacy.kind, "date")

        # Ephemeral dentist & health follow-ups
        dentist = pd.add_ephemeral_followup(
            "นัดทำฟัน",
            check_in_after=now - timedelta(hours=1),
            kind="appointment",
            note="ถอนฟันคุด",
        )
        future_back = pd.add_ephemeral_followup(
            "ปวดหลัง",
            check_in_after=now + timedelta(hours=5),
            kind="health",
        )
        self.assertEqual([d.id for d in pd.due_followups(now)], [dentist.id])

        # Upcoming dates banner should include birthday, exclude ephemeral/health unless requested
        up_labels = [it.label for _, it in pd.upcoming(days=7, today=now.date())]
        self.assertIn("วันเกิดแฟน", up_labels)
        self.assertNotIn("ปวดหลัง", up_labels)
        self.assertEqual(future_back.kind, "health")

        self.assertTrue(pd.mark_checked_in(dentist.id, now=now))
        self.assertEqual(pd.due_followups(now), [])

    def test_wishlist_check_in_after_gating_and_due_followups(self) -> None:
        wl = WishlistManager()
        now = datetime(2026, 12, 16, 16, 0, 0)
        future_wish = wl.add(
            "อยากกินข้าวเหนียวมะม่วง",
            urgency="medium",
            check_in_after=(now + timedelta(hours=3)).isoformat(),
            kind="craving",
        )
        self.assertEqual(wl.score(future_wish, now), 0.0)
        self.assertEqual(wl.due_followups(now), [])

        later = now + timedelta(hours=4)  # 20:00 evening prime window
        self.assertGreaterEqual(wl.score(future_wish, later), 0.7)
        due = wl.due_followups(later)
        self.assertEqual([w.id for w in due], [future_wish.id])

    def test_sidecar_parse_and_agent_routing_plus_proactive_delivery(self) -> None:
        raw_craving = json.dumps({
            "sentiment": "positive",
            "intensity": 0.4,
            "topic": "food",
            "summary": "craving mango sticky rice",
            "micro_followup": {
                "kind": "craving",
                "label": "กินข้าวเหนียวมะม่วง",
                "check_in_hours": 3,
                "note": "บ่นอยากกินหลังเลิกงาน",
            },
        })
        parsed = TurnSidecar.parse(raw_craving)
        self.assertEqual(parsed.micro_followup["kind"], "craving")

        # Backward-compat when micro_followup omitted
        self.assertEqual(TurnSidecar.parse('{"sentiment":"neutral"}').micro_followup, {})

        provider = _mock_provider(raw_craving)
        agent = Agent(provider=provider, session_id="line:U81", memory_dir=str(self.root / "context" / "memory"))
        agent._do_affect_analysis("อยากกินข้าวเหนียวมะม่วงจัง", "เดี๋ยวเลิกงานแวะซื้อสิ")
        wishes = agent._wishlist.list_pending()
        self.assertTrue(any("ข้าวเหนียวมะม่วง" in w.text for w in wishes))

        # Health/appointment follow-up routes to PersonalDates and delivers via Unified Proactive Gate
        pd = PersonalDates()
        now = datetime(2026, 12, 16, 16, 0, 0)
        mf = pd.add_ephemeral_followup("นัดหมอฟัน", check_in_after=now - timedelta(minutes=30), kind="appointment")

        sm = MagicMock()
        sm.get.return_value = agent
        sm.get_or_create.return_value = agent
        sm.acquire.return_value.__aenter__ = AsyncMock(return_value=None)
        sm.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        line_bot = MagicMock()
        line_bot.quota.can_push.return_value = True
        line_bot.send_message = AsyncMock(return_value=True)
        line_bot._session_id.side_effect = lambda uid: f"line:{uid}"

        pm = ProactiveMessenger(sm, line_bot=line_bot)
        agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})
        agent.provider = _mock_provider("ไปหาหมอฟันเป็นไงบ้าง เจ็บไหม")
        with patch("herandhim.scheduler.proactive.random.random", return_value=0.99), \
             patch("herandhim.scheduler.proactive.random.uniform", return_value=0.01):
            asyncio.run(pm._tick("U81", channel="line", now=now))

        line_bot.send_message.assert_awaited()
        self.assertEqual(PersonalDates().due_followups(now), [])
        reloaded = [x for x in PersonalDates().all() if x.id == mf.id][0]
        self.assertTrue(bool(reloaded.checked_in_at))


# ── 8.2 Couple Culture ───────────────────────────────────────────────────────


class TestCoupleCulture82(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()
        self._write_cfg({"agent": {"language": "th"}})

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_inside_joke_cooldown_nicknames_and_rituals(self) -> None:
        store = CoupleCultureStore()
        now = datetime(2026, 12, 18, 21, 15, 0)  # Friday 21:15

        joke = store.add_inside_joke("เด็กติดชานม", "สั่งหวานศูนย์แต่แอบเติมไข่มุก", cooldown_hours=48.0, now=now)
        store.set_nickname("user", "เจ้าดื้อ", stage="dating", now=now)
        store.set_nickname("companion", "คุณแฟน", stage="dating", now=now)

        # Volatile includes joke + nicknames before cooldown
        directive, joke_ids = store.format_for_volatile(stage="dating", is_thai=True, now=now)
        self.assertIn("เจ้าดื้อ", directive)
        self.assertIn("เด็กติดชานม", directive)
        self.assertEqual(joke_ids, [joke.id])

        # Detecting joke usage in reply activates 48h cooldown
        used = store.detect_used_jokes("โอเคเลย เจ้าดื้อ เด็กติดชานม เอาอีกแก้วไหม", joke_ids, now=now)
        self.assertEqual(used, [joke.id])
        dir_cool, ids_cool = store.format_for_volatile(stage="dating", is_thai=True, now=now + timedelta(hours=12))
        self.assertNotIn("เด็กติดชานม", dir_cool)
        self.assertEqual(ids_cool, [])

        # After 49h cooldown expires, joke is available again
        _, ids_later = store.format_for_volatile(stage="dating", is_thai=True, now=now + timedelta(hours=49))
        self.assertEqual(ids_later, [joke.id])

        # Ritual day/hour matching + stage gate + once-per-day dedupe
        self.assertEqual(parse_weekdays("ศุกร์"), [4])
        rit = store.add_ritual(
            "แชร์เพลงคืนวันศุกร์",
            "ส่งเพลงก่อนนอนคืนวันศุกร์",
            days_of_week=["fri"],
            hour=21,
            min_stage="getting_close",
        )
        self.assertEqual(store.due_rituals(now, stage="just_met"), [])
        self.assertEqual([r.id for r in store.due_rituals(now, stage="getting_close")], [rit.id])
        store.mark_ritual_triggered(rit.id, now=now)
        self.assertEqual(store.due_rituals(now + timedelta(minutes=15), stage="dating"), [])

    def test_sidecar_couple_culture_and_proactive_ritual_delivery(self) -> None:
        raw_cc = json.dumps({
            "sentiment": "positive",
            "intensity": 0.6,
            "couple_culture": {
                "inside_joke": {"phrase": "หัวหน้าแมวส้ม", "context": "แมวชอบมานั่งทับคีย์บอร์ด"},
                "user_nickname": "เหมียวน้อย",
                "ritual": {
                    "name": "ทายเมนูเที่ยง",
                    "days_of_week": [0, 1, 2, 3, 4],
                    "hour": 11,
                    "prompt_hint": "ทายว่าเที่ยงนี้กินอะไร",
                },
            },
        })
        parsed = TurnSidecar.parse(raw_cc)
        self.assertEqual(parsed.couple_culture["user_nickname"], "เหมียวน้อย")

        provider = _mock_provider(raw_cc)
        agent = Agent(provider=provider, session_id="line:U82", memory_dir=str(self.root / "context" / "memory"))
        agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})
        agent._do_affect_analysis("หัวหน้าแมวส้มมานั่งทับคีย์บอร์ดอีกแล้ว", "555 เหมียวน้อยโดนคุมงานแล้ว")

        nicks = agent.memory.couple_culture.get_nicknames()
        self.assertEqual(nicks["current_user"], "เหมียวน้อย")
        self.assertEqual(len(agent.memory.couple_culture.list_inside_jokes()), 1)

        # Friday 11:30 triggers "ทายเมนูเที่ยง" ritual via ProactiveMessenger
        fri_noon = datetime(2026, 12, 18, 11, 30, 0)
        sm = MagicMock()
        sm.get.return_value = agent
        sm.get_or_create.return_value = agent
        sm.acquire.return_value.__aenter__ = AsyncMock(return_value=None)
        sm.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        line_bot = MagicMock()
        line_bot.quota.can_push.return_value = True
        line_bot.send_message = AsyncMock(return_value=True)
        line_bot._session_id.side_effect = lambda uid: f"line:{uid}"

        agent.provider = _mock_provider("เที่ยงนี้เหมียวน้อยกินกะเพราแน่เลยใช่ไหม")
        pm = ProactiveMessenger(sm, line_bot=line_bot)
        with patch("herandhim.scheduler.proactive.random.random", return_value=0.99), \
             patch("herandhim.scheduler.proactive.random.uniform", return_value=0.01):
            asyncio.run(pm._tick("U82", channel="line", now=fri_noon))

        line_bot.send_message.assert_awaited()
        self.assertEqual(agent.memory.couple_culture.due_rituals(fri_noon, stage="dating"), [])


# ── 8.3 Co-Experience & Pin-Protected Photo Throwback ────────────────────────


class TestCoExperienceAndThrowback83(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()
        self._write_cfg({"agent": {"language": "th"}})

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_focus_quiet_gate_watch_mode_and_due_checkin(self) -> None:
        store = CoExperienceStore()
        t0 = datetime(2026, 12, 16, 14, 0, 0)
        sess = store.start_focus("line:U83", title="อ่านหนังสือสอบ", duration_minutes=30, now=t0)
        self.assertTrue(store.is_quiet_focus_active("line:U83", now=t0 + timedelta(minutes=10)))

        # Hard gate suppresses casual check-in while focusing
        allowed, reason = evaluate_hard_gates(
            ProactiveCandidate(id="checkin:general", source="checkin", topic="hi", prompt_hint="hi", priority=30),
            session_id="line:U83",
            now=t0 + timedelta(minutes=10),
            quiet_range=(0, 8),
            max_daily=6,
            focus_quiet_active=True,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "co_experience_focus_quiet")

        # After 30m, focus check-in is due and passes hard gates
        t_due = t0 + timedelta(minutes=31)
        self.assertFalse(store.is_quiet_focus_active("line:U83", now=t_due))
        due = store.due_check_ins(now=t_due, session_id="line:U83")
        self.assertEqual([d.id for d in due], [sess.id])
        allowed_co, reason_co = evaluate_hard_gates(
            ProactiveCandidate(id=f"co_exp:{sess.id}", source="co_experience", topic=sess.title, prompt_hint="break", priority=92, allow_when_busy=True),
            session_id="line:U83",
            now=t_due,
            quiet_range=(0, 8),
            max_daily=6,
            focus_quiet_active=False,
        )
        self.assertTrue(allowed_co, reason_co)

        # Agent tool starts watch party and injects volatile directive
        agent = Agent(provider=_mock_provider("สนุกมาก"), session_id="line:U83", memory_dir=str(self.root / "context" / "memory"))
        tc = MagicMock()
        tc.function.name = "co_experience"
        tc.function.arguments = json.dumps({"action": "start_watch", "title": "Your Name", "duration_minutes": 110})
        res = agent._execute_tool_call(tc)
        self.assertIn("watch_party", res)
        volatile = "\n".join(m["content"] for m in agent._get_pruned_messages() if "[[VOLATILE]]" in str(m.get("content")))
        self.assertIn("Your Name", volatile)

    def test_photo_album_pin_protection_survives_120d_cleanup_and_throwback_sends(self) -> None:
        album = PhotoAlbum(retention_days=30)
        now = datetime(2026, 12, 16, 18, 0, 0)

        # User photo archived from data URL & pinned (120 days old)
        b64_img = base64.b64encode(b"\xff\xd8\xff\xe0FAKEJPEG").decode("ascii")
        pinned_entry = album.add_user_photo_data_url(
            f"data:image/jpeg;base64,{b64_img}",
            caption="ทริปทะเลบางแสนด้วยกัน",
            pinned=True,
            timestamp=now - timedelta(days=120),
        )
        self.assertIsNotNone(pinned_entry)

        # Unpinned 40-day-old photo should be pruned
        unpinned_entry = album.add_user_photo_bytes(
            b"\xff\xd8\xff\xe0OLDUNPINNED",
            caption="ใบเสร็จเก่า",
            pinned=False,
            timestamp=now - timedelta(days=40),
        )

        removed = album.cleanup(now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.isfile(unpinned_entry["path"]))
        self.assertTrue(os.path.isfile(pinned_entry["path"]))
        self.assertEqual(len(album.list_pinned()), 1)

        # Throwback selects the pinned 120-day-old photo and sends via LINE send_photo
        tb_cands = album.throwback_candidates(now=now, min_age_days=14)
        self.assertEqual([c["id"] for c in tb_cands], [pinned_entry["id"]])

        agent = Agent(provider=_mock_provider("จำทริปบางแสนวันนั้นได้ไหม คิดถึงจัง"), session_id="line:U83tb", memory_dir=str(self.root / "context" / "memory"))
        agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})

        sm = MagicMock()
        sm.get.return_value = agent
        sm.get_or_create.return_value = agent
        sm.acquire.return_value.__aenter__ = AsyncMock(return_value=None)
        sm.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        line_bot = MagicMock()
        line_bot.quota.can_push.return_value = True
        line_bot.send_photo = AsyncMock(return_value=True)
        line_bot.send_message = AsyncMock(return_value=True)
        line_bot._session_id.side_effect = lambda uid: f"line:{uid}"

        pm = ProactiveMessenger(sm, line_bot=line_bot)
        with patch("herandhim.scheduler.proactive.random.random", return_value=0.01), \
             patch("herandhim.scheduler.proactive.random.uniform", return_value=0.1):
            asyncio.run(pm._tick("U83tb", channel="line", now=now))

        line_bot.send_photo.assert_awaited()
        updated_entry = album.get_entry(pinned_entry["id"])
        self.assertEqual(updated_entry["throwback_count"], 1)


# ── 8.4 Thought-of-You & Emotional Voice Surprise (Thai TTS) ────────────────


class TestThoughtOfYouAndThaiTTS84(_TempHomeMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_home()
        self._write_cfg({"agent": {"language": "th"}, "companion": {"gender": "female"}})
        tts._piper_voice = None
        tts._piper_voice_key = None

    def tearDown(self) -> None:
        self._cleanup_temp_home()

    def test_thought_of_you_extracts_positive_interests_and_respects_cooldown(self) -> None:
        agent = Agent(provider=_mock_provider("ok"), session_id="line:U84", memory_dir=str(self.root / "context" / "memory"))
        agent.memory.remember("Polycat, Three Man Down", key="favorite_music_band")
        agent.memory.remember("cilantro", key="dislike_food")

        interests = thought_of_you.extract_user_interests(agent)
        keys = [i["key"] for i in interests]
        self.assertIn("mem:favorite_music_band", keys)
        self.assertNotIn("mem:dislike_food", keys)

        now = datetime(2026, 12, 16, 17, 0, 0)
        st = thought_of_you.ThoughtOfYouStore()
        cand = thought_of_you.discover_thought_of_you(
            agent,
            is_thai=True,
            search_fn=lambda q: "Polycat ปล่อยซิงเกิลใหม่สัปดาห์นี้",
            now=now,
            store=st,
        )
        self.assertIsNotNone(cand)
        self.assertIn("Polycat", cand["finding"])
        st.mark_surfaced(cand["interest_key"], now=now)
        self.assertIsNone(thought_of_you.discover_thought_of_you(agent, is_thai=True, now=now + timedelta(hours=12), store=st))

    def test_thai_tts_strip_edge_neural_and_voice_surprise_gating(self) -> None:
        self.assertTrue(tts.is_thai_text("คิดถึงนะ"))
        self.assertFalse(tts.is_thai_text("hello world"))
        # Preserve Chinese/English behavior + normalize Thai chat slang
        self.assertEqual(tts.strip_for_speech("想你了宝贝～😘 **晚安**"), "想你了宝贝～ 晚安")
        self.assertEqual(tts.strip_for_speech("5555 คิดถึงงงงงมาก 🥰"), "ฮ่าๆ คิดถึงงมาก")

        # Mock edge_tts streaming Thai neural audio
        fake_edge = types.ModuleType("edge_tts")
        seen_voice: dict[str, str] = {}

        class Communicate:
            def __init__(self, text, voice):
                seen_voice["voice"] = voice

            async def stream(self):
                yield {"type": "audio", "data": b"ID3THAI_MP3"}

        fake_edge.Communicate = Communicate
        self._write_cfg({"agent": {"language": "th"}, "companion": {"gender": "female"}, "tts": {"provider": "edge"}})
        with patch.dict(sys.modules, {"edge_tts": fake_edge}):
            clip = asyncio.run(tts.synthesize_async("สุขสันต์วันเกิดนะเธอ"))
        self.assertIsNotNone(clip)
        self.assertEqual(clip.format, "mp3")
        self.assertEqual(seen_voice["voice"], "th-TH-PremwadeeNeural")

        # Voice surprise gating: blocked in just_met, allowed on birthday/late-night distress, cooled down after send
        ledger = tts.VoiceSurpriseLedger()
        dec_early = tts.evaluate_voice_surprise("สุขสันต์วันเกิดนะ", is_birthday=True, stage="just_met", ledger=ledger)
        self.assertFalse(dec_early["send_voice"])

        dec_bday = tts.evaluate_voice_surprise(
            "สุขสันต์วันเกิดนะ ขอให้มีความสุขมากๆ 🎂",
            session_id="line:U84",
            is_birthday=True,
            stage="dating",
            ledger=ledger,
            now_ts=1000.0,
        )
        self.assertTrue(dec_bday["send_voice"])
        self.assertEqual(dec_bday["reason"], "birthday")
        ledger.record_sent("line:U84", reason="birthday", now_ts=1000.0)

        dec_cd = tts.evaluate_voice_surprise(
            "กอดๆ นะคืนนี้",
            session_id="line:U84",
            hour=23,
            user_high_distress=True,
            stage="dating",
            ledger=ledger,
            now_ts=2000.0,
        )
        self.assertFalse(dec_cd["send_voice"])
        self.assertEqual(dec_cd["reason"], "cooldown")

    def test_line_bot_voice_surprise_and_fallback_when_tts_unavailable(self) -> None:
        self._write_cfg({
            "agent": {"language": "th"},
            "channels": {
                "line": {
                    "channelSecret": "sec",
                    "channelAccessToken": "tok",
                    "publicBaseUrl": "https://bot.example.com",
                    "sendStickers": False,
                }
            },
            "life": {"humanImperfection": False},
        })
        sm = MagicMock(spec=SessionManager)
        agent = Agent(provider=_mock_provider("กอดๆ นะ คืนนี้อยู่ข้างๆ เสมอ"), session_id="line:U84v", memory_dir=str(self.root / "context" / "memory"))
        agent.persona_instruction = "Warm Thai girlfriend"
        agent.memory.relationship.update({"trust": 65.0, "intimacy": 65.0})
        agent._last_user_high_distress = True
        sm.get_or_create.return_value = agent
        sm.acquire.return_value.__aenter__ = AsyncMock(return_value=None)
        sm.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        bot = LineBot(sm, channel_secret="sec", channel_access_token="tok", public_base_url="https://bot.example.com")
        bot.show_loading_animation = AsyncMock(return_value=True)
        bot.reply_messages = AsyncMock(return_value=True)

        fake_now = datetime(2026, 12, 16, 23, 30, 0)
        with patch("herandhim.core.timectx.now_in_bot_tz", return_value=fake_now), \
             patch("herandhim.core.tts.synthesize_async", new=AsyncMock(return_value=tts.VoiceClip(data=b"MP3DATA", format="mp3"))):
            asyncio.run(bot._process_turn(
                target_id="U84v",
                user_id="U84v",
                source_type="user",
                reply_token="rtok1",
                user_text="วันนี้เหนื่อยมากเลย",
                image_parts=[],
                has_voice=False,
            ))

        sent_msgs = bot.reply_messages.await_args.args[1]
        self.assertEqual(sent_msgs[0]["type"], "audio")

        # When TTS returns None, falls back seamlessly to text reply
        bot.reply_messages.reset_mock()
        tts.VoiceSurpriseLedger().path.unlink(missing_ok=True)
        with patch("herandhim.core.timectx.now_in_bot_tz", return_value=fake_now), \
             patch("herandhim.core.tts.synthesize_async", new=AsyncMock(return_value=None)):
            asyncio.run(bot._process_turn(
                target_id="U84v",
                user_id="U84v",
                source_type="user",
                reply_token="rtok2",
                user_text="ยังเครียดอยู่เลย",
                image_parts=[],
                has_voice=False,
            ))

        fallback_msgs = bot.reply_messages.await_args.args[1]
        self.assertEqual(fallback_msgs[0]["type"], "text")
        agent._bg_executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
