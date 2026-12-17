"""Tests for the comprehensive Web Settings API, live scheduler hot-reload,
and dashboard Settings UI invariants.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi.testclient import TestClient

from herandhim import config, server
from herandhim.scheduler.overnight import JOB_ID as OVERNIGHT_JOB_ID
from herandhim.scheduler.overnight import register_overnight_consolidation
from herandhim.scheduler.proactive import (
    ProactiveMessenger,
    get_proactive_chat_id,
)
from herandhim.scheduler.selfie_task import SelfieScheduler
from herandhim.web.app import create_app

ROOT = pathlib.Path(__file__).resolve().parent.parent


class _IsolatedHomeMixin:
    def _setup_home(self) -> pathlib.Path:
        self._tmp = tempfile.TemporaryDirectory()
        self._home = pathlib.Path(self._tmp.name)
        self._orig_home_env = os.environ.get("HERANDHIM_HOME")
        self._orig_base = config._HERANDHIM_BASE
        os.environ["HERANDHIM_HOME"] = str(self._home)
        config._HERANDHIM_BASE = self._home
        config._configs.clear()
        config._config_paths.clear()
        return self._home

    def _teardown_home(self) -> None:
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


class TestWebSettingsAPI(unittest.TestCase, _IsolatedHomeMixin):
    def setUp(self) -> None:
        self._setup_home()

    def tearDown(self) -> None:
        self._teardown_home()

    def test_get_config_returns_masked_secrets_and_runtime_status(self) -> None:
        self._write_cfg({
            "llm": {
                "provider": "deepseek",
                "deepseek": {"apiKey": "sk-secret-value-1234", "model": "deepseek-chat"},
            },
            "proactive": {"enabled": True, "maxDaily": 6, "quietStart": 0, "quietEnd": 8},
        })
        client = TestClient(create_app(None, host="127.0.0.1"))
        r = client.get("/api/config")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("config", body)
        self.assertIn("secretsSet", body)
        self.assertIn("runtime", body)
        self.assertTrue(body["secretsSet"].get("llm.deepseek.apiKey"))
        self.assertNotIn("sk-secret-value-1234", json.dumps(body["config"]))
        self.assertIn("****", body["config"]["llm"]["deepseek"]["apiKey"])

    def test_patch_save_merges_deeply_and_preserves_untouched_keys_and_secrets(self) -> None:
        cfg_path = self._write_cfg({
            "llm": {
                "provider": "deepseek",
                "deepseek": {"apiKey": "sk-keep-me-9999", "model": "deepseek-chat"},
            },
            "channels": {
                "telegram": {"token": "123456:AAKeepMeToken12345678901234567890"},
                "line": {
                    "channelSecret": "keep-line-secret-123456",
                    "channelAccessToken": "keep-line-token-123456",
                    "userId": "U1234",
                },
            },
            "integrations": {"google_calendar": {"api_key": "cal-secret"}},
            "companion": {"companionName": "Momo"},
            "proactive": {"enabled": True, "maxDaily": 6, "quietStart": 0, "quietEnd": 8},
        })
        fake_provider = object()
        with patch("herandhim.server.reload_runtime_settings", return_value={"schedulerRunning": False}) as mock_reload, \
             patch("herandhim.web.app._maybe_start_channels", AsyncMock(return_value=[])):
            client = TestClient(create_app(None, build_provider_fn=lambda: fake_provider, host="127.0.0.1"))
            r = client.post("/api/config", json={
                "patch": {
                    "proactive": {"enabled": False, "maxDaily": 4, "quietStart": 23, "quietEnd": 7, "probMin": 0.01, "probMax": 0.02},
                    "selfie": {"enabled": True, "schedule": ["9:5", "20:00", "09:05"], "maxDaily": 2, "proactiveProbability": 0.25},
                    "llm": {"provider": "deepseek", "deepseek": {"model": "deepseek-reasoner"}},
                    "stt": {"provider": "local", "local": {"model": "small", "device": "cpu", "computeType": "int8", "language": "th"}},
                    "tts": {"provider": "local", "local": {"engine": "piper", "voice": "th_TH-voice"}},
                    "memory": {"consolidation": True, "overnightConsolidation": True, "overnightHour": 4, "overnightArchiveDays": 7},
                    "storage": {"eventsRetentionDays": 60, "turnsRetentionDays": 180, "autoVacuumOnPrune": False},
                    "agent": {"language": "th", "wishlistEnabled": False, "bucketListEnabled": True, "verbose": True},
                    "quota": {"diskMb": 500, "dailyMessages": 100, "dailyPhotos": 10},
                    "channels": {"telegram": {"replyInKindVoice": "true", "voiceReplyMaxChars": 250, "allowedUsers": ["111", "222"], "requireMention": True}},
                },
            })

        self.assertEqual(r.status_code, 200, r.text)
        res = r.json()
        self.assertTrue(res["ok"])
        self.assertTrue(res["providerReady"])
        mock_reload.assert_called_once_with(provider=fake_provider)

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        # Untouched secrets and sections remain intact
        self.assertEqual(saved["llm"]["deepseek"]["apiKey"], "sk-keep-me-9999")
        self.assertEqual(saved["channels"]["telegram"]["token"], "123456:AAKeepMeToken12345678901234567890")
        self.assertEqual(saved["channels"]["line"]["userId"], "U1234")
        self.assertEqual(saved["integrations"]["google_calendar"]["api_key"], "cal-secret")
        self.assertEqual(saved["companion"]["companionName"], "Momo")
        # Patched & normalized values persisted
        self.assertFalse(saved["proactive"]["enabled"])
        self.assertEqual(saved["proactive"]["quietStart"], 23)
        self.assertEqual(saved["proactive"]["quietEnd"], 7)
        self.assertEqual(saved["selfie"]["schedule"], ["09:05", "20:00"])
        self.assertEqual(saved["llm"]["deepseek"]["model"], "deepseek-reasoner")
        self.assertEqual(saved["channels"]["telegram"]["allowedUsers"], [111, 222])
        self.assertEqual(saved["agent"]["language"], "th")
        self.assertEqual(saved["quota"]["diskMb"], 500)

    def test_clear_secrets_clears_only_requested_secret_paths(self) -> None:
        cfg_path = self._write_cfg({
            "tavily": {"apiKey": "tvly-secret-1234"},
            "deepgram": {"apiKey": "dg-secret-5678"},
            "proactive": {"enabled": True},
        })
        client = TestClient(create_app(None, host="127.0.0.1"))
        r = client.post("/api/config", json={
            "patch": {"proactive": {"enabled": True}},
            "clearSecrets": ["tavily.apiKey", "proactive.enabled"],
        })
        self.assertEqual(r.status_code, 200)
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["tavily"]["apiKey"], "")
        self.assertEqual(saved["deepgram"]["apiKey"], "dg-secret-5678")
        self.assertTrue(saved["proactive"]["enabled"])

    def test_validation_rejects_bad_inputs_without_modifying_disk(self) -> None:
        cfg_path = self._write_cfg({"proactive": {"enabled": True, "maxDaily": 6}})
        before = cfg_path.read_text(encoding="utf-8")
        client = TestClient(create_app(None, host="127.0.0.1"))

        bad_payloads = [
            {"patch": {"proactive": {"quietStart": 25}}},
            {"patch": {"proactive": {"probMin": 0.5, "probMax": 0.1}}},
            {"patch": {"selfie": {"schedule": ["25:99"]}}},
            {"patch": {"memory": {"overnightHour": -1}}},
            {"patch": {"concurrency": {"maxAgents": 0}}},
            {"patch": {"heartbeat": {"intervalSec": 1}}},
            {"patch": {"channels": {"telegram": {"allowedUsers": ["not-an-int"]}}}},
        ]
        for payload in bad_payloads:
            r = client.post("/api/config", json=payload)
            self.assertEqual(r.status_code, 400, f"Expected 400 for {payload}, got {r.status_code}")
            self.assertFalse(r.json().get("ok"))

        self.assertEqual(cfg_path.read_text(encoding="utf-8"), before)

    def test_proactive_primary_channel_save_and_validation(self) -> None:
        cfg_path = self._write_cfg({"proactive": {"enabled": True, "maxDaily": 6}})
        with patch("herandhim.server.reload_runtime_settings", return_value={"schedulerRunning": False}), \
             patch("herandhim.web.app._maybe_start_channels", AsyncMock(return_value=[])):
            client = TestClient(create_app(None, host="127.0.0.1"))

            for raw, expected in (("telegram", "telegram"), ("LINE", "line"), ("all", "all")):
                r = client.post("/api/config", json={"patch": {"proactive": {"primaryChannel": raw}}})
                self.assertEqual(r.status_code, 200, r.text)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["proactive"]["primaryChannel"], expected)

            for bad in ("discord", "", True):
                r = client.post("/api/config", json={"patch": {"proactive": {"primaryChannel": bad}}})
                self.assertEqual(r.status_code, 400, f"Expected 400 for {bad!r}")
                self.assertFalse(r.json().get("ok"))

            saved_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_after["proactive"]["primaryChannel"], "all")

    def test_legacy_full_config_save_still_preserves_secrets(self) -> None:
        cfg_path = self._write_cfg({
            "llm": {"provider": "openai", "openai": {"apiKey": "sk-openai-legacy-1234", "model": "gpt-4o-mini"}},
        })
        client = TestClient(create_app(None, host="127.0.0.1"))
        cur = client.get("/api/config").json()["config"]
        cur["llm"]["openai"]["model"] = "gpt-4o"
        r = client.post("/api/config", json={"config": cur})
        self.assertEqual(r.status_code, 200)
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["llm"]["openai"]["apiKey"], "sk-openai-legacy-1234")
        self.assertEqual(saved["llm"]["openai"]["model"], "gpt-4o")

    def test_arsenal_connect_disconnect_syncs_with_runtime_config(self) -> None:
        cfg_path = self._write_cfg({
            "tavily": {"apiKey": "tvly-existing-key-1234"},
        })
        client = TestClient(create_app(None, host="127.0.0.1"))

        # GET /api/tools detects tavily key already present in herandhim.json
        tools_res = client.get("/api/tools").json()["tools"]
        by_name = {t["name"]: t for t in tools_res}
        self.assertEqual(by_name["tavily"]["status"], "activated")
        self.assertEqual(by_name["deepgram"]["status"], "not_connected")

        # Connecting tools mirrors into runtime config keys
        for tool_name, expected_path, secret in (
            ("deepgram", ("deepgram", "apiKey"), "dg-test-key-987654"),
            ("elevenlabs", ("elevenlabs", "apiKey"), "el-test-key-987654"),
            ("openai_images", ("skills", "openai", "apiKey"), "sk-img-test-987654"),
        ):
            r = client.post(f"/api/tools/{tool_name}/connect", json={"api_key": secret})
            self.assertEqual(r.status_code, 200, r.text)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            cur = saved
            for seg in expected_path:
                cur = cur[seg]
            self.assertEqual(cur, secret)

        # Disconnecting clears both integrations and runtime config key
        r_del = client.delete("/api/tools/tavily")
        self.assertEqual(r_del.status_code, 200)
        saved_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_after["tavily"]["apiKey"], "")
        self.assertNotIn("tavily", saved_after.get("integrations", {}))
        tools_after = {t["name"]: t for t in client.get("/api/tools").json()["tools"]}
        self.assertEqual(tools_after["tavily"]["status"], "not_connected")


class TestSchedulerHotReload(unittest.IsolatedAsyncioTestCase, _IsolatedHomeMixin):
    def setUp(self) -> None:
        self._setup_home()
        self._orig_server_state = (
            server._global_scheduler,
            server._cron_scheduler,
            server._session_manager,
            server._proactive_messenger,
            server._selfie_scheduler,
            server._active_provider,
            server._shared_rag,
        )

    def tearDown(self) -> None:
        (
            server._global_scheduler,
            server._cron_scheduler,
            server._session_manager,
            server._proactive_messenger,
            server._selfie_scheduler,
            server._active_provider,
            server._shared_rag,
        ) = self._orig_server_state
        self._teardown_home()

    async def test_proactive_tick_stops_when_disabled_and_unregister_removes_job(self) -> None:
        self._write_cfg({"proactive": {"enabled": False, "maxDaily": 6}})
        sched = AsyncIOScheduler()
        sched.start()
        try:
            sm = MagicMock()
            tg = MagicMock()
            pm = ProactiveMessenger(session_manager=sm, telegram_bot=tg)
            pm.register(sched, 12345, channel="telegram")
            self.assertIsNotNone(sched.get_job("proactive_tick"))

            # Even if scheduled job fires while disabled, _tick returns early
            await pm._tick(12345, channel="telegram")
            sm.get.assert_not_called()

            self.assertTrue(pm.unregister(sched, channel="telegram"))
            self.assertIsNone(sched.get_job("proactive_tick"))
            self.assertFalse(pm.unregister(sched, channel="telegram"))
        finally:
            sched.shutdown(wait=False)

    async def test_selfie_scheduler_reregister_clears_stale_slots_and_disables(self) -> None:
        self._write_cfg({
            "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
            "selfie": {"enabled": True, "schedule": ["09:00", "21:00"]},
        })
        sched = AsyncIOScheduler()
        sched.start()
        try:
            ss = SelfieScheduler(scheduler=sched)
            self.assertEqual(ss.register(), 2)
            self.assertEqual(sorted(j.id for j in sched.get_jobs()), ["selfie_09:00", "selfie_21:00"])

            # Update schedule -> old slots removed
            self._write_cfg({
                "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
                "selfie": {"enabled": True, "schedule": ["12:30"]},
            })
            self.assertEqual(ss.register(), 1)
            self.assertEqual([j.id for j in sched.get_jobs()], ["selfie_12:30"])

            # Disable -> all selfie jobs removed & _fire is a no-op
            self._write_cfg({
                "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
                "selfie": {"enabled": False, "schedule": ["12:30"]},
            })
            self.assertEqual(ss.register(), 0)
            self.assertEqual([j for j in sched.get_jobs() if j.id.startswith("selfie_")], [])
            with patch("herandhim.scheduler.selfie_task.take_selfie") as mock_take:
                await ss._fire()
                mock_take.assert_not_called()
        finally:
            sched.shutdown(wait=False)

    async def test_overnight_and_server_reload_runtime_settings(self) -> None:
        self._write_cfg({
            "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
            "proactive": {"enabled": True, "chatId": 999},
            "selfie": {"enabled": True, "schedule": ["10:00", "18:00"]},
            "memory": {"overnightConsolidation": True, "overnightHour": 2},
        })
        sched = AsyncIOScheduler()
        sched.start()
        try:
            fake_provider = object()
            self.assertTrue(register_overnight_consolidation(sched, fake_provider, None))
            self.assertIsNotNone(sched.get_job(OVERNIGHT_JOB_ID))

            sm = MagicMock()
            sm._store = None
            sm.list_sessions.return_value = ["web:dashboard"]
            pm = ProactiveMessenger(session_manager=sm, telegram_bot=SimpleNamespace())
            ss = SelfieScheduler(scheduler=sched)

            server._global_scheduler = sched
            server._cron_scheduler = MagicMock()
            server._session_manager = sm
            server._proactive_messenger = pm
            server._selfie_scheduler = ss
            server._active_provider = fake_provider

            reloaded = server.reload_runtime_settings(provider=fake_provider)
            self.assertTrue(reloaded["schedulerRunning"])
            self.assertTrue(reloaded["proactiveEnabled"])
            self.assertEqual(reloaded["selfieSlots"], 2)
            self.assertTrue(reloaded["overnightEnabled"])
            self.assertIsNotNone(sched.get_job("proactive_tick"))

            status = server.get_runtime_settings_status()
            self.assertEqual(status["selfie"]["activeSlots"], ["10:00", "18:00"])
            self.assertTrue(status["proactive"]["telegramJobActive"])
            self.assertTrue(status["overnight"]["jobActive"])

            # Now disable proactive, selfie, overnight and reload
            self._write_cfg({
                "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
                "proactive": {"enabled": False, "chatId": 999},
                "selfie": {"enabled": False, "schedule": ["10:00", "18:00"]},
                "memory": {"overnightConsolidation": False},
            })
            reloaded2 = server.reload_runtime_settings(provider=fake_provider)
            self.assertFalse(reloaded2["proactiveEnabled"])
            self.assertEqual(reloaded2["selfieSlots"], 0)
            self.assertFalse(reloaded2["overnightEnabled"])
            self.assertIsNone(sched.get_job("proactive_tick"))
            self.assertIsNone(sched.get_job(OVERNIGHT_JOB_ID))
        finally:
            sched.shutdown(wait=False)

    async def test_primary_channel_filters_reload_proactive_tick_and_selfies(self) -> None:
        self._write_cfg({
            "persona": {"timezone": "Asia/Bangkok"},
            "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
            "channels": {
                "telegram": {"chatId": 777001},
                "line": {"userId": "Uline001"},
            },
            "proactive": {"enabled": True, "primaryChannel": "all", "quietStart": 0, "quietEnd": 8},
            "selfie": {"enabled": True, "schedule": ["10:00"]},
        })
        self.assertEqual(get_proactive_chat_id(), 777001)

        sched = AsyncIOScheduler()
        sched.start()
        try:
            sm = MagicMock()
            sm._store = None
            sm.list_sessions.return_value = []
            tg_bot = SimpleNamespace(_on_chat_id_learned=lambda _cid: None, send_photo=AsyncMock())
            line_bot = SimpleNamespace(
                _on_user_id_learned=lambda _uid: None,
                quota=SimpleNamespace(can_push=lambda _n=1: True),
                send_photo=AsyncMock(return_value=True),
            )
            pm = ProactiveMessenger(session_manager=sm, telegram_bot=tg_bot, line_bot=line_bot)
            ss = SelfieScheduler(telegram_bot=tg_bot, scheduler=sched, line_bot=line_bot)

            server._global_scheduler = sched
            server._cron_scheduler = MagicMock()
            server._session_manager = sm
            server._proactive_messenger = pm
            server._selfie_scheduler = ss
            server._active_provider = object()

            # 1. "all" registers both jobs
            reloaded = server.reload_runtime_settings()
            self.assertEqual(reloaded["proactivePrimaryChannel"], "all")
            self.assertIsNotNone(sched.get_job("proactive_tick"))
            self.assertIsNotNone(sched.get_job("proactive_tick_line"))
            status = server.get_runtime_settings_status()
            self.assertEqual(status["proactive"]["primaryChannel"], "all")
            self.assertTrue(status["proactive"]["telegramConnected"])
            self.assertTrue(status["proactive"]["lineConnected"])
            self.assertEqual(status["proactive"]["telegramChatId"], 777001)
            self.assertEqual(status["proactive"]["lineUserId"], "Uline001")

            # 2. "telegram" keeps only proactive_tick and clears LINE learned callback
            self._write_cfg({
                "persona": {"timezone": "Asia/Bangkok"},
                "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
                "channels": {"telegram": {"chatId": 777001}, "line": {"userId": "Uline001"}},
                "proactive": {"enabled": True, "primaryChannel": "telegram", "quietStart": 0, "quietEnd": 8},
                "selfie": {"enabled": True, "schedule": ["10:00"]},
            })
            reloaded_tg = server.reload_runtime_settings()
            self.assertEqual(reloaded_tg["proactivePrimaryChannel"], "telegram")
            self.assertIsNotNone(sched.get_job("proactive_tick"))
            self.assertIsNone(sched.get_job("proactive_tick_line"))
            self.assertIsNone(line_bot._on_user_id_learned)

            # 3. "line" keeps only proactive_tick_line and clears Telegram learned callback
            self._write_cfg({
                "persona": {"timezone": "Asia/Bangkok"},
                "skills": {"seedream": {"apiKey": "ark-test-key-1234"}},
                "channels": {"telegram": {"chatId": 777001}, "line": {"userId": "Uline001"}},
                "proactive": {"enabled": True, "primaryChannel": "line", "quietStart": 0, "quietEnd": 8},
                "selfie": {"enabled": True, "schedule": ["10:00"]},
            })
            reloaded_line = server.reload_runtime_settings()
            self.assertEqual(reloaded_line["proactivePrimaryChannel"], "line")
            self.assertIsNone(sched.get_job("proactive_tick"))
            self.assertIsNotNone(sched.get_job("proactive_tick_line"))
            self.assertIsNone(tg_bot._on_chat_id_learned)

            # _tick skips disallowed channel, unless allow_any_channel=True (e.g. co-experience check-in)
            await pm._tick(777001, channel="telegram")
            sm.get.assert_not_called()
            with patch.object(pm, "_collect_candidates", return_value=[]) as mock_collect:
                await pm._tick(777001, channel="telegram", allow_any_channel=True)
                mock_collect.assert_called_once()

            # SelfieScheduler._fire delivers only to LINE when primaryChannel="line"
            fake_img = self._home / "selfie.jpg"
            fake_img.write_bytes(b"JPG")
            fake_res = SimpleNamespace(path=str(fake_img), caption=lambda: "hi")
            with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_res):
                await ss._fire(now=datetime(2026, 12, 16, 12, 0))
            tg_bot.send_photo.assert_not_awaited()
            line_bot.send_photo.assert_awaited_once()
        finally:
            sched.shutdown(wait=False)


class TestDashboardSettingsUI(unittest.TestCase):
    def test_settings_panels_and_dashboard_invariants(self) -> None:
        html = (ROOT / "herandhim/web/static/index.html").read_text(encoding="utf-8")

        # Sub-tabs and key controls exist (Simple + Advanced)
        for expected in (
            "settings-panel-companion",
            "settings-panel-proactive",
            "settings-panel-models",
            "settings-panel-preferences",
            "cfg-advanced-toggle",
            "cfg-adv",
            "selectProactivePreset",
            "cfg-proactive-enabled",
            "cfg-proactive-primaryChannel",
            "selectProactiveChannel",
            "cfg-proactive-maxDaily",
            "cfg-proactive-quietStart",
            "cfg-proactive-quietEnd",
            "cfg-selfie-enabled",
            "cfg-selfie-proactiveProbability",
            "cfg-llm-provider",
            "cfg-image-provider",
            "cfg-stt-provider",
            "cfg-tts-provider",
            "cfg-agent-language",
            "cfg-memory-overnightConsolidation",
            "cfg-save-btn",
        ):
            self.assertIn(expected, html)

        # Duplicated Arsenal / Connections inputs must NOT be in Settings
        for duplicated in (
            "cfg-tavily-apiKey",
            "cfg-deepgram-apiKey",
            "cfg-elevenlabs-apiKey",
            "cfg-line-monthlyPushCap",
        ):
            self.assertNotIn(duplicated, html)

        # Identity editors remain reachable
        for doc in ("soul", "persona", "tools", "index"):
            self.assertIn(f"openIdentityEditor('{doc}')", html)

        # No uncalled JS functions
        funcs = set(re.findall(r"function\s+([\w$]+)\s*\(", html))
        uncalled = sorted(
            f for f in funcs
            if len(re.findall(r"\b" + re.escape(f) + r"\b", html)) <= 1
        )
        self.assertEqual(uncalled, [])

        # No external script/link URLs or CDNs
        for m in re.finditer(r'<(script|link)\b[^>]*\b(src|href)="([^"]+)"', html):
            url = m.group(3)
            self.assertIsNone(re.match(r"^(https?:)?//", url), f"External URL found: {url}")


if __name__ == "__main__":
    unittest.main()
