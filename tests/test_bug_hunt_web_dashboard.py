"""Phase 5 Bug-Hunt regression tests for Web Dashboard, Config Schema, and Sanctum APIs."""

from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from herandhim import companion, config
from herandhim.core import life_sim
from herandhim.core.image_gen.photo_album import PhotoAlbum
from herandhim.core.memory.emotional_graph import RelationshipStore
from herandhim.core.memory.storage import MemoryStorage
from herandhim.core.storage import StorageManager
from herandhim.web.app import create_app

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "herandhim" / "web" / "static" / "index.html"


class _IsolatedWebMixin:
    def _setup_home(self) -> pathlib.Path:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._home = pathlib.Path(self._tmp.name)
        self._orig_home_env = os.environ.get("HERANDHIM_HOME")
        self._orig_base = config._HERANDHIM_BASE
        os.environ["HERANDHIM_HOME"] = str(self._home)
        config._HERANDHIM_BASE = self._home
        config._configs.clear()
        config._config_paths.clear()
        StorageManager.reset_for_tests()
        return self._home

    def _teardown_home(self) -> None:
        StorageManager.reset_for_tests()
        config._configs.clear()
        config._config_paths.clear()
        config._HERANDHIM_BASE = self._orig_base
        if self._orig_home_env is None:
            os.environ.pop("HERANDHIM_HOME", None)
        else:
            os.environ["HERANDHIM_HOME"] = self._orig_home_env
        self._tmp.cleanup()

    def _write_cfg(self, data: dict) -> pathlib.Path:
        p = self._home / "herandhim.json"
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        config.load(str(p), force=True)
        return p


class TestPhase5ConfigSchemaAndValidation(unittest.TestCase, _IsolatedWebMixin):
    def setUp(self) -> None:
        self._setup_home()

    def tearDown(self) -> None:
        self._teardown_home()

    def test_phase3_to_8_config_round_trip_and_validation_bounds(self) -> None:
        """BUG-024: /api/config must validate & persist all Phase 3-8 keys and reject NaN/bad types."""
        cfg_path = self._write_cfg({"llm": {"provider": "deepseek", "deepseek": {"apiKey": "sk-keep-1234"}}})
        with patch("herandhim.server.reload_runtime_settings", return_value={"schedulerRunning": False}), \
             patch("herandhim.web.app._maybe_start_channels", AsyncMock(return_value=[])):
            client = TestClient(create_app(None, host="127.0.0.1"))

            bad_payloads = [
                {"patch": {"channels": {"line": {"textDebounceSec": -0.5}}}},
                {"patch": {"channels": {"line": {"burstMode": "invalid_mode"}}}},
                {"patch": {"web": {"textDebounceSec": -1.0}}},
                {"patch": {"web": {"burstPacing": "yes"}}},
                {"patch": {"tts": {"voiceSurprise": "yes"}}},
                {"patch": {"tts": {"voiceSurpriseCooldownHours": 0.2}}},
                {"patch": {"tts": {"voiceSurpriseMaxChars": 10}}},
                {"patch": {"agent": {"idleOnlyCompaction": "no"}}},
                {"patch": {"proactive": {"probMin": float("nan")}}},
            ]
            for payload in bad_payloads:
                if payload["patch"].get("proactive", {}).get("probMin") != payload["patch"].get("proactive", {}).get("probMin"):
                    # NaN cannot be JSON-encoded in standard RFC 8259; test string "nan" too
                    payload = {"patch": {"proactive": {"probMin": "nan"}}}
                r = client.post("/api/config", json=payload)
                self.assertEqual(r.status_code, 400, f"Expected 400 for {payload}, got {r.status_code}: {r.text}")

            good_patch = {
                "channels": {
                    "line": {
                        "textDebounceSec": 2.4,
                        "burstMode": "realistic",
                        "sendStickers": False,
                        "imageDebounceSec": 3.0,
                    },
                },
                "web": {
                    "textDebounceSec": 0.8,
                    "burstPacing": False,
                },
                "relationship": {
                    "startMode": "dating",
                    "pacing": "slow_burn",
                    "conflictSensitivity": "sensitive",
                },
                "life": {
                    "busyMode": False,
                    "humanImperfection": False,
                },
                "proactive": {
                    "dReflection": False,
                },
                "tts": {
                    "voiceSurprise": False,
                    "voiceSurpriseCooldownHours": 12.0,
                    "voiceSurpriseMaxChars": 180,
                },
                "agent": {
                    "idleOnlyCompaction": False,
                },
            }
            r_ok = client.post("/api/config", json={"patch": good_patch})
            self.assertEqual(r_ok.status_code, 200, r_ok.text)

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["channels"]["line"]["textDebounceSec"], 2.4)
        self.assertEqual(saved["channels"]["line"]["burstMode"], "realistic")
        self.assertFalse(saved["channels"]["line"]["sendStickers"])
        self.assertEqual(saved["web"]["textDebounceSec"], 0.8)
        self.assertFalse(saved["web"]["burstPacing"])
        self.assertFalse(saved["tts"]["voiceSurprise"])
        self.assertEqual(saved["tts"]["voiceSurpriseCooldownHours"], 12.0)
        self.assertEqual(saved["tts"]["voiceSurpriseMaxChars"], 180)
        self.assertFalse(saved["agent"]["idleOnlyCompaction"])
        self.assertEqual(saved["llm"]["deepseek"]["apiKey"], "sk-keep-1234")

        self.assertEqual(config.line_text_debounce_sec(), 2.4)
        self.assertEqual(config.line_burst_mode(), "realistic")
        self.assertFalse(config.line_send_stickers())
        self.assertEqual(config.web_text_debounce_sec(), 0.8)
        self.assertFalse(config.web_burst_pacing())
        self.assertFalse(config.voice_surprise_enabled())
        self.assertEqual(config.voice_surprise_cooldown_hours(), 12.0)
        self.assertEqual(config.voice_surprise_max_chars(), 180)


class TestPhase5SanctumAndIdentityContracts(unittest.TestCase, _IsolatedWebMixin):
    def setUp(self) -> None:
        self._setup_home()

    def tearDown(self) -> None:
        self._teardown_home()

    def test_sanctum_milestones_reflects_relationship_store_4_stages(self) -> None:
        """BUG-025: /api/sanctum/milestones must expose 4-stage RelationshipStore state."""
        self._write_cfg({"relationship": {"startMode": "dating", "pacing": "fast"}})
        rel = RelationshipStore(str(self._home / "context" / "affect"))
        rel.reset_for_start_mode("dating")

        with TestClient(create_app(None, host="127.0.0.1")) as client:
            res = client.get("/api/sanctum/milestones")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("relationship", body)
        self.assertEqual(body["relationship"]["stage"], "dating")
        self.assertGreaterEqual(body["relationship"]["closeness"], 50.0)
        self.assertEqual(body["bonding"]["stage"], "dating")
        self.assertGreaterEqual(body["bonding"]["closeness"], 50.0)

    def test_sanctum_status_surfaces_live_plan_activity_when_idle_and_offline(self) -> None:
        """BUG-025: /api/sanctum/status tagline reflects live LifeSim plan activity even when free."""
        plan = life_sim.parse_llm_plan_output(
            json.dumps({
                "mood": "สดใส",
                "slots": [
                    {"start": "00:00", "end": "23:59", "activity": "นั่งวาดรูปอยู่คาเฟ่", "availability": "free"},
                ],
            }),
            date_str=datetime.now().date().isoformat(),
        )
        life_sim.save_structured_plan(plan, lang="th")

        with TestClient(create_app(None, host="127.0.0.1")) as client:
            body = client.get("/api/sanctum/status").json()
        self.assertTrue(body["lifeStatus"]["has_plan"])
        self.assertIn("นั่งวาดรูปอยู่คาเฟ่", body["tagline"])

    def test_sanctum_status_separates_presence_label_and_truncates_long_tagline(self) -> None:
        """/api/sanctum/status keeps concise presenceLabel separate from long activity text."""
        long_activity = "นอนเล่นโทรศัพท์บนเตียง พิมพ์คุยเรื่องสัพเพเหระและอ้อนคุณแฟนก่อนนอนยาวๆ"
        plan_free = life_sim.parse_llm_plan_output(
            json.dumps({
                "mood": "สบายๆ",
                "slots": [
                    {"start": "00:00", "end": "23:59", "activity": long_activity, "availability": "free"},
                ],
            }),
            date_str=datetime.now().date().isoformat(),
        )
        life_sim.save_structured_plan(plan_free, lang="th")

        with TestClient(create_app(None, host="127.0.0.1")) as client:
            offline_body = client.get("/api/sanctum/status").json()
            self.assertEqual(offline_body["presenceLabel"], "Resting")
            self.assertEqual(offline_body["lifeStatus"]["activity"], long_activity)
            self.assertTrue(offline_body["tagline"].endswith("…"))
            self.assertLessEqual(len(offline_body["tagline"]), 48)

            idle_ts = datetime.now(timezone.utc) - timedelta(minutes=15)
            with patch("herandhim.web.sanctum_api._fetch_last_message_at", return_value=idle_ts):
                idle_body = client.get("/api/sanctum/status").json()
            self.assertEqual(idle_body["status"], "idle")
            self.assertEqual(idle_body["presenceLabel"], "Thinking of you")
            self.assertEqual(idle_body["tagline"], "Thinking of you")

            plan_busy = life_sim.parse_llm_plan_output(
                json.dumps({
                    "mood": "โฟกัส",
                    "slots": [
                        {"start": "00:00", "end": "23:59", "activity": long_activity, "availability": "busy"},
                    ],
                }),
                date_str=datetime.now().date().isoformat(),
            )
            life_sim.save_structured_plan(plan_busy, lang="th")
            busy_body = client.get("/api/sanctum/status").json()
            self.assertEqual(busy_body["presenceLabel"], "Busy")
            self.assertTrue(busy_body["tagline"].endswith("…"))
            self.assertLessEqual(len(busy_body["tagline"]), 48)

    def test_sanctum_photos_preserves_caption_pinned_and_supports_pin_toggle(self) -> None:
        """BUG-025: /api/sanctum/photos preserves PhotoAlbum caption and pinned state."""
        album = PhotoAlbum()
        img_file = self._home / "sample.jpg"
        img_file.write_bytes(b"\xff\xd8\xff\xe0test")
        album.add(
            str(img_file),
            kind="selfie",
            prompt="cafe",
            metadata={"activity": "drinking matcha"},
            caption="มัทฉะแก้วโปรดของเราสองคน",
            pinned=True,
        )

        client = TestClient(create_app(None, host="127.0.0.1"))
        res = client.get("/api/sanctum/photos")
        self.assertEqual(res.status_code, 200)
        items = res.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["caption"], "มัทฉะแก้วโปรดของเราสองคน")
        self.assertTrue(items[0]["pinned"])

        # Toggle pin via endpoint
        fname = items[0]["filename"]
        r_unpin = client.post(f"/api/sanctum/photo/{fname}/pin", json={"pinned": False})
        self.assertEqual(r_unpin.status_code, 200)
        self.assertFalse(r_unpin.json()["pinned"])
        items_after = client.get("/api/sanctum/photos").json()["items"]
        self.assertFalse(items_after[0]["pinned"])

    def test_api_identity_reads_persona_md_not_appearance_md(self) -> None:
        """BUG-026: /api/identity must prefer persona.md over appearance.md."""
        with patch("herandhim.core.localize.localize_identity_files_async"):
            companion.apply_choices({
                "userName": "ต้น",
                "userGender": "male",
                "userAge": "26-35",
                "userCountry": "TH",
                "userLanguage": "th",
                "companionName": "โคมิ",
                "companionGender": "female",
                "companionAge": "26-35",
                "companionOccupation": "designer",
                "companionCountry": "TH",
                "companionRegion": "Bangkok",
                "archetype": "playful",
                "dynamic": "romance",
                "tone": "sweet",
                "proactivity": "attentive",
                "stress": "listen",
                "deepTalk": "everyday",
                "traits": ["affectionate", "playful", "witty"],
            })

        client = TestClient(create_app(None, host="127.0.0.1"))
        body = client.get("/api/identity").json()
        self.assertTrue(body["personaConfigured"])
        self.assertIn("โคมิ", body["persona"])
        self.assertNotIn("# Appearance", body["persona"])

    def test_api_memories_works_when_provider_is_not_configured(self) -> None:
        """BUG-025: /api/memories should still surface persisted memories before LLM key setup."""
        ms = MemoryStorage(str(self._home / "context" / "memory"))
        ms.set("favorite_food", "ชาบูหม่าล่า")

        client = TestClient(create_app(None, host="127.0.0.1"))
        body = client.get("/api/memories").json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["entries"][0]["value"], "ชาบูหม่าล่า")

    def test_format_milestone_when_uses_bot_timezone(self) -> None:
        """BUG-025: _format_milestone_when respects bot timezone rather than raw UTC date."""
        from herandhim.web import sanctum_api

        self._write_cfg({"user": {"timezone": "Asia/Bangkok"}})
        # 2026-12-16 18:00 UTC is 2026-12-17 01:00 in Asia/Bangkok
        now_bkk = datetime(2026, 12, 17, 9, 0, tzinfo=timezone(timedelta(hours=7)))
        ts_str = "2026-12-16T18:00:00+00:00"
        formatted = sanctum_api._format_milestone_when(ts_str, now=now_bkk)
        self.assertTrue(formatted.startswith("Today,"), f"Expected Today in Bangkok TZ, got {formatted!r}")


class TestPhase5DashboardHtmlContracts(unittest.TestCase):
    def test_index_html_controls_and_bug_fixes(self) -> None:
        """BUG-024, BUG-025, BUG-027, BUG-028: verify index.html bindings and defaults."""
        html = INDEX_HTML.read_text(encoding="utf-8")

        # 1. isolation.perGroup must default to false (=== true), never !== false
        self.assertIn("setChk('cfg-isolation-perGroup', _cfgGet(c, 'isolation', 'perGroup') === true)", html)
        self.assertNotIn("setChk('cfg-isolation-perGroup', _cfgGet(c, 'isolation', 'perGroup') !== false)", html)

        # 2. New Phase 3-8 Settings controls exist and are wired
        for elem_id in (
            "cfg-proactive-dReflection",
            "cfg-line-textDebounceSec",
            "cfg-line-burstMode",
            "cfg-line-sendStickers",
            "cfg-web-textDebounceSec",
            "cfg-web-burstPacing",
            "cfg-tts-voiceSurprise",
            "cfg-tts-voiceSurpriseCooldownHours",
            "cfg-tts-voiceSurpriseMaxChars",
            "cfg-agent-idleOnlyCompaction",
        ):
            self.assertIn(elem_id, html, f"Missing UI element {elem_id} in index.html")

        # 3. Duplicate _esc definition removed
        esc_defs = re.findall(r"function\s+_esc\s*\(", html)
        self.assertEqual(len(esc_defs), 1, f"Expected single _esc definition, found {len(esc_defs)}")

        # 4. Dashboard uses RelationshipStore stage on #stat-level
        self.assertIn("b.stage", html)

        # 5. Onboarding skip triggers wizard; Getting Started completion prevents TG modal spam
        self.assertIn("herandhim_getting_started_done", html)

        # 6. Today presence and live activity are separated cleanly
        self.assertIn('id="today-activity"', html)
        self.assertIn('id="today-presence-dot"', html)
        self.assertIn("d.presenceLabel", html)
        self.assertNotIn("`${line} · ${ls.activity}`", html)


if __name__ == "__main__":
    unittest.main()
