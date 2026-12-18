"""Unit tests for LINE Messaging API channel, media store, push quota, and scheduler integration."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from herandhim import config
from herandhim.channels.line_bot import (
    LineBot,
    LineMediaStore,
    LinePushQuota,
    format_sticker_cue,
    verify_signature,
)
from herandhim.scheduler.proactive import ProactiveMessenger
from herandhim.scheduler.selfie_task import SelfieScheduler
from herandhim.session_manager import SessionManager


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


class _FakeMemory:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def list_all(self) -> dict[str, str]:
        return {k: v for k, v in self.items}

    def remember(self, value: str, key: str | None = None) -> None:
        self.items.append((key or "k", value))


class _FakeAgent:
    def __init__(self, session_id: str, *, companion: bool = True, reply: str = "โอเคเลย\n\nเดี๋ยวคุยกันนะ") -> None:
        self.session_id = session_id
        self.soul_instruction = "soul" if companion else ""
        self.persona_instruction = "persona" if companion else ""
        self.provider = type("FakeProvider", (), {"supports_images": False})()
        self.loaded_skill_names: list[str] = ["demo"]
        self.memory = _FakeMemory()
        self.messages: list[dict] = [{"role": "system", "content": "sys"}]
        self.received_inputs: list = []
        self.reply_text = reply
        self.compaction_count = 0

    def consume_attachments(self) -> list[dict]:
        return []

    def chat(self, user_input):
        self.received_inputs.append(user_input)
        return self.reply_text

    def chat_proactive(self, prompt: str) -> str:
        self.received_inputs.append(prompt)
        return self.reply_text

    def compact(self, instruction: str | None = None) -> str:
        self.compaction_count += 1
        return f"Compacted ({instruction or 'auto'})"


class TestLineBot(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name)
        (self.home / "context").mkdir(parents=True, exist_ok=True)
        self._orig_home = config._HERANDHIM_BASE
        self._orig_env = dict(os.environ)

        config._HERANDHIM_BASE = self.home
        config._configs.clear()
        config._config_paths.clear()
        cfg_file = self.home / "herandhim.json"
        cfg_file.write_text(json.dumps({"channels": {"line": {}}, "agent": {"language": "th"}}), encoding="utf-8")
        config.load(str(cfg_file), force=True)

        self.agents: dict[str, _FakeAgent] = {}

        def _make_agent(sid: str) -> _FakeAgent:
            agent = _FakeAgent(sid)
            self.agents[sid] = agent
            return agent

        self.sm = SessionManager(
            agent_factory=_make_agent,
            max_concurrent=2,
        )

    def tearDown(self) -> None:
        config._HERANDHIM_BASE = self._orig_home
        config._configs.clear()
        config._config_paths.clear()
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmpdir.cleanup()

    def test_verify_signature(self) -> None:
        secret = "my_line_channel_secret_123"
        body = b'{"events":[]}'
        sig = _sign(body, secret)

        self.assertTrue(verify_signature(body, sig, secret))
        self.assertFalse(verify_signature(b'{"events":[1]}', sig, secret))
        self.assertFalse(verify_signature(body, sig, "wrong_secret"))
        self.assertFalse(verify_signature(body, None, secret))
        self.assertFalse(verify_signature(body, "", secret))

    def test_push_quota_cap_and_month_rollover(self) -> None:
        qpath = self.home / "context" / "line_push_quota.json"
        quota = LinePushQuota(path=qpath, monthly_cap=3)

        self.assertTrue(quota.can_push(2))
        self.assertTrue(quota.consume(2))
        self.assertEqual(quota.status()["used"], 2)
        self.assertEqual(quota.status()["remaining"], 1)

        self.assertFalse(quota.can_push(2))
        self.assertFalse(quota.consume(2))
        self.assertTrue(quota.consume(1))
        self.assertEqual(quota.status()["remaining"], 0)

        # Simulate past month in JSON -> should reset automatically on next read
        qpath.write_text(json.dumps({"month": "1999-01", "used": 3}), encoding="utf-8")
        self.assertTrue(quota.can_push(3))
        self.assertEqual(quota.status()["used"], 0)

        # Unlimited when cap == 0
        unlimited = LinePushQuota(path=qpath, monthly_cap=0)
        self.assertTrue(unlimited.can_push(999))
        self.assertIsNone(unlimited.status()["remaining"])

    def test_media_store_register_fetch_and_expiry(self) -> None:
        store = LineMediaStore()
        tok_bytes = store.register_bytes(b"hello-audio", "audio/mp4", ttl=60)
        fetched = store.get(tok_bytes)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched[0], b"hello-audio")
        self.assertEqual(fetched[1], "audio/mp4")

        img = self.home / "pic.png"
        img.write_bytes(b"PNGDATA")
        tok_file = store.register_file(img, "image/png", ttl=60)
        fetched_file = store.get(tok_file)
        self.assertEqual(fetched_file[0], img)
        self.assertEqual(fetched_file[1], "image/png")

        self.assertIsNone(store.get("../etc/passwd"))
        self.assertIsNone(store.get("short"))

        # Expire manually
        store._items[tok_bytes] = (b"hello-audio", "audio/mp4", 0.0)
        self.assertIsNone(store.get(tok_bytes))

    async def test_text_event_reply_burst_and_session_id(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
            quota=LinePushQuota(path=self.home / "context" / "q.json", monthly_cap=180),
        )
        learned: list[str] = []
        bot._on_user_id_learned = learned.append

        long_user_msg = "วันนี้ไปเจออะไรมาบ้าง เล่าให้ฟังหน่อยสิอยากรู้มากเลย"
        payload = {
            "events": [{
                "type": "message",
                "replyToken": "rt-001",
                "source": {"type": "user", "userId": "Uabc123"},
                "message": {"id": "m1", "type": "text", "text": long_user_msg},
            }]
        }
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
            patch("herandhim.channels.line_bot.maybe_add_typo_correction", side_effect=lambda parts, **kw: parts),
        ):
            await bot.handle_webhook_payload(payload)
            await asyncio.sleep(0)

        self.assertIn("line:Uabc123", self.agents)
        self.assertEqual(self.agents["line:Uabc123"].received_inputs, [long_user_msg])
        self.assertEqual(learned, ["Uabc123"])
        self.assertEqual(config.get_str("channels", "line", "userId"), "Uabc123")
        self.assertEqual(bot.quota.status()["used"], 0)

        reply_calls = [c for c in calls if c[0].endswith("/message/reply")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(reply_calls[0][1]["replyToken"], "rt-001")
        self.assertEqual(
            reply_calls[0][1]["messages"],
            [
                {"type": "text", "text": "โอเคเลย"},
                {"type": "text", "text": "เดี๋ยวคุยกันนะ"},
            ],
        )
        await client.aclose()

    async def test_reply_failure_falls_back_to_push_and_counts_quota(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            body = json.loads(request.content.decode("utf-8"))
            calls.append((url, body))
            if url.endswith("/message/reply"):
                return httpx.Response(400, json={"message": "Invalid reply token"})
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "q.json", monthly_cap=10)
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
            quota=quota,
        )
        ok = await bot._send_reply_or_push(
            "U1", "expired-rt",
            [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        )
        self.assertTrue(ok)
        self.assertEqual(quota.status()["used"], 1)
        self.assertTrue(any(u.endswith("/message/push") for u, _ in calls))
        await client.aclose()

    async def test_allowed_users_blocks_unauthorized(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            allowed_users=["Uallowed"],
            http_client=client,
        )
        await bot.handle_webhook_payload({
            "events": [{
                "type": "message",
                "replyToken": "rt-deny",
                "source": {"type": "user", "userId": "Uintruder"},
                "message": {"id": "m2", "type": "text", "text": "hello"},
            }]
        })
        self.assertEqual(len(self.agents), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["replyToken"], "rt-deny")
        await client.aclose()

    async def test_slash_commands(self) -> None:
        replies: list[str] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            for m in body.get("messages", []):
                if "text" in m:
                    replies.append(m["text"])
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        first_agent = self.sm.get_or_create("line:Ucmd")
        await bot.handle_webhook_payload({
            "events": [{
                "type": "message",
                "replyToken": "rt-s",
                "source": {"type": "user", "userId": "Ucmd"},
                "message": {"id": "m3", "type": "text", "text": "/status"},
            }]
        })
        self.assertTrue(any("line:Ucmd" in r and "LINE Push" in r for r in replies))

        await bot.handle_webhook_payload({
            "events": [{
                "type": "message",
                "replyToken": "rt-r",
                "source": {"type": "user", "userId": "Ucmd"},
                "message": {"id": "m4", "type": "text", "text": "/reset"},
            }]
        })
        self.assertIsNot(self.sm.get("line:Ucmd"), first_agent)
        await client.aclose()

    async def test_image_event_downloads_and_calls_vision(self) -> None:
        replies: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/message/img99/content" in url:
                return httpx.Response(200, content=b"FAKEJPEG", headers={"content-type": "image/jpeg"})
            replies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            image_debounce_sec=0.0,
            http_client=client,
        )
        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-img",
                    "source": {"type": "user", "userId": "Uimg"},
                    "message": {"id": "img99", "type": "image"},
                }]
            })

        sent_input = self.agents["line:Uimg"].received_inputs[0]
        self.assertIsInstance(sent_input, list)
        self.assertEqual(sent_input[1]["type"], "image_url")
        expected_b64 = base64.b64encode(b"FAKEJPEG").decode("ascii")
        self.assertEqual(sent_input[1]["image_url"]["url"], f"data:image/jpeg;base64,{expected_b64}")
        self.assertTrue(len(replies) >= 1)
        await client.aclose()

    async def test_image_debounce_combines_with_followup_text(self) -> None:
        replies: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/message/img_cap/content" in url:
                return httpx.Response(200, content=b"FOODPIC", headers={"content-type": "image/jpeg"})
            replies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            image_debounce_sec=0.15,
            http_client=client,
        )
        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-img-old",
                    "source": {"type": "user", "userId": "Udeb"},
                    "message": {"id": "img_cap", "type": "image"},
                }]
            })
            # Caption arrives shortly after -> cancels debounce timer & combines into 1 turn
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-text-new",
                    "source": {"type": "user", "userId": "Udeb"},
                    "message": {"id": "txt_cap", "type": "text", "text": "กินข้าวร้านนี้อร่อยมาก"},
                }]
            })
            for _ in range(40):
                if any(r.get("replyToken") for r in replies):
                    break
                await asyncio.sleep(0.05)

        inputs = self.agents["line:Udeb"].received_inputs
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0][0], {"type": "text", "text": "กินข้าวร้านนี้อร่อยมาก"})
        self.assertEqual(inputs[0][1]["type"], "image_url")
        reply_calls = [r for r in replies if r.get("replyToken")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(reply_calls[0]["replyToken"], "rt-text-new")
        await bot.stop_async()
        await client.aclose()

    async def test_image_debounce_coalesces_multiple_images_and_flushes(self) -> None:
        replies: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/message/imgA/content" in url:
                return httpx.Response(200, content=b"PIC_A", headers={"content-type": "image/jpeg"})
            if "/message/imgB/content" in url:
                return httpx.Response(200, content=b"PIC_B", headers={"content-type": "image/png"})
            replies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            image_debounce_sec=0.05,
            http_client=client,
        )
        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            await bot.handle_webhook_payload({
                "events": [
                    {
                        "type": "message",
                        "replyToken": "rt-a",
                        "source": {"type": "user", "userId": "Uburst"},
                        "message": {"id": "imgA", "type": "image"},
                    },
                    {
                        "type": "message",
                        "replyToken": "rt-b",
                        "source": {"type": "user", "userId": "Uburst"},
                        "message": {"id": "imgB", "type": "image"},
                    },
                ]
            })
            for _ in range(40):
                if any(r.get("replyToken") for r in replies):
                    break
                await asyncio.sleep(0.05)

        inputs = self.agents["line:Uburst"].received_inputs
        self.assertEqual(len(inputs), 1)
        self.assertEqual(len(inputs[0]), 3)  # text placeholder + 2 images
        self.assertEqual(inputs[0][1]["type"], "image_url")
        self.assertEqual(inputs[0][2]["type"], "image_url")
        reply_calls = [r for r in replies if r.get("replyToken")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(reply_calls[0]["replyToken"], "rt-b")
        await bot.stop_async()
        await client.aclose()

    async def test_voice_event_stt_and_reply_in_kind(self) -> None:
        sent_payloads: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/message/aud1/content" in url:
                return httpx.Response(200, content=b"M4ABYTES", headers={"content-type": "audio/mp4"})
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

        # 1. Without publicBaseUrl -> falls back to text
        bot_no_pub = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            public_base_url="",
            http_client=client,
        )
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.core.stt.transcribe_bytes_async", AsyncMock(return_value="หิวข้าว")),
        ):
            await bot_no_pub.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-v1",
                    "source": {"type": "user", "userId": "Uvoice"},
                    "message": {"id": "aud1", "type": "audio"},
                }]
            })

        self.assertEqual(self.agents["line:Uvoice"].received_inputs[0], "หิวข้าว")
        self.assertEqual(sent_payloads[-1]["messages"][0]["type"], "text")

        # 2. With HTTPS publicBaseUrl + mocked TTS -> sends LINE audio message
        store = LineMediaStore()
        bot_https = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            public_base_url="https://example.trycloudflare.com",
            http_client=client,
            media_store=store,
        )
        fake_clip = type("Clip", (), {"data": b"MP3BYTES", "format": "mp3"})()
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.core.stt.transcribe_bytes_async", AsyncMock(return_value="ไปกินข้าวกัน")),
            patch("herandhim.core.tts.reply_in_kind_mode", return_value="true"),
            patch("herandhim.core.tts.should_voice_reply", return_value=True),
            patch("herandhim.core.tts.synthesize_async", AsyncMock(return_value=fake_clip)),
        ):
            await bot_https.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-v2",
                    "source": {"type": "user", "userId": "Uvoice"},
                    "message": {"id": "aud1", "type": "audio"},
                }]
            })

        audio_msg = sent_payloads[-1]["messages"][0]
        self.assertEqual(audio_msg["type"], "audio")
        self.assertTrue(audio_msg["originalContentUrl"].startswith("https://example.trycloudflare.com/media/line/"))
        token = audio_msg["originalContentUrl"].rsplit("/", 1)[-1]
        self.assertEqual(store.get(token), (b"MP3BYTES", "audio/mpeg"))
        await client.aclose()

    async def test_sticker_event_contextual_cue(self) -> None:
        th_cue = format_sticker_cue(
            {"packageId": "11537", "stickerId": "52002735", "keywords": ["love", "happy"], "text": "รักนะ"},
            is_thai=True,
        )
        self.assertIn("love, happy", th_cue)
        self.assertIn("รักนะ", th_cue)

        en_fallback = format_sticker_cue({"packageId": "1", "stickerId": "2"}, is_thai=False)
        self.assertIn("package=1", en_fallback)
        self.assertIn("sticker=2", en_fallback)

        async def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        with patch("herandhim.channels.line_bot.reply_delay", return_value=0.0):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-stk",
                    "source": {"type": "user", "userId": "Ustk"},
                    "message": {"id": "s1", "type": "sticker", "packageId": "446", "stickerId": "1988", "keywords": ["hug"]},
                }]
            })
        self.assertIn("hug", self.agents["line:Ustk"].received_inputs[0])
        await client.aclose()

    def test_fastapi_webhook_and_media_with_access_token_enabled(self) -> None:
        from herandhim.channels.line_bot import get_media_store
        from herandhim.web import app as web_app_module

        secret = "test_line_secret_987"
        cfg_file = self.home / "herandhim.json"
        cfg_file.write_text(
            json.dumps({
                "web": {"host": "127.0.0.1", "accessToken": "super_secret_dashboard_token_1234"},
                "channels": {"line": {"channelSecret": secret, "channelAccessToken": "line_tok_1234567890"}},
            }),
            encoding="utf-8",
        )
        config.load(str(cfg_file), force=True)

        web_app_module._active_bots.clear()
        app = web_app_module.create_app(None)
        client = TestClient(app)

        # Protected API route must require dashboard Bearer token
        self.assertEqual(client.get("/api/user/line").status_code, 401)
        authed = {"Authorization": "Bearer super_secret_dashboard_token_1234"}
        res_get = client.get("/api/user/line", headers=authed)
        self.assertEqual(res_get.status_code, 200)
        body_get = res_get.json()
        self.assertTrue(body_get["configured"])
        self.assertNotIn(secret, json.dumps(body_get))
        self.assertNotIn("line_tok_1234567890", json.dumps(body_get))

        res_post = client.post(
            "/api/user/line",
            headers=authed,
            json={"publicBaseUrl": "https://demo.trycloudflare.com", "monthlyPushCap": 150, "allowedUsers": "U1, U2"},
        )
        self.assertEqual(res_post.status_code, 200)
        self.assertEqual(res_post.json()["monthlyPushCap"], 150)
        self.assertEqual(res_post.json()["allowedUsers"], ["U1", "U2"])

        # /webhook/line bypasses dashboard Bearer auth and authenticates via X-Line-Signature
        ping_body = b'{"destination":"Ubot","events":[]}'
        bad_res = client.post("/webhook/line", content=ping_body, headers={"X-Line-Signature": "bad"})
        self.assertEqual(bad_res.status_code, 403)

        good_res = client.post(
            "/webhook/line",
            content=ping_body,
            headers={"X-Line-Signature": _sign(ping_body, secret)},
        )
        self.assertEqual(good_res.status_code, 200)
        self.assertTrue(good_res.json()["ok"])

        # /media/line/{token} serves without dashboard Bearer auth
        tok = get_media_store().register_bytes(b"IMGDATA", "image/jpeg")
        media_res = client.get(f"/media/line/{tok}")
        self.assertEqual(media_res.status_code, 200)
        self.assertEqual(media_res.content, b"IMGDATA")
        self.assertEqual(client.get("/media/line/nonexistent_token_12345").status_code, 404)

    async def test_proactive_and_selfie_respect_line_push_quota(self) -> None:
        async def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "pq.json", monthly_cap=2)
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            public_base_url="https://demo.trycloudflare.com",
            http_client=client,
            quota=quota,
        )

        # 1. Proactive message consumes 1 push slot
        t_morning = datetime(2026, 12, 16, 10, 0)
        t_afternoon = datetime(2026, 12, 16, 16, 0)
        proactive = ProactiveMessenger(session_manager=self.sm, line_bot=bot)
        with patch.object(proactive, "_maybe_send_selfie", AsyncMock()):
            await proactive._generate_and_send("Upro", t_morning, channel="line")
        self.assertEqual(quota.status()["used"], 1)
        self.assertEqual(proactive._today_counts.get("line"), 1)

        # 2. Selfie with caption consumes 1 push API call (image + caption share 1 call)
        fake_img = self.home / "selfie.jpg"
        fake_img.write_bytes(b"JPGDATA")
        fake_result = MagicMock()
        fake_result.path = str(fake_img)
        fake_result.caption.return_value = "selfie~"

        cfg_file = self.home / "herandhim.json"
        cfg_file.write_text(
            json.dumps({"proactive": {"lineUserId": "Upro"}, "channels": {"line": {"monthlyPushCap": 2}}}),
            encoding="utf-8",
        )
        config.load(str(cfg_file), force=True)

        selfie_sched = SelfieScheduler(line_bot=bot)
        with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_result) as mock_selfie:
            await selfie_sched._fire(now=t_afternoon)
            self.assertEqual(mock_selfie.call_count, 1)
        self.assertEqual(quota.status()["used"], 2)

        # 3. Exhausted quota -> neither proactive nor selfie triggers LLM/image generation
        prev_calls = len(self.agents["line:Upro"].received_inputs)
        await proactive._tick("Upro", channel="line", now=t_afternoon)
        self.assertEqual(len(self.agents["line:Upro"].received_inputs), prev_calls)

        with patch("herandhim.scheduler.selfie_task.take_selfie", return_value=fake_result) as mock_selfie_blocked:
            await selfie_sched._fire(now=t_afternoon)
            self.assertEqual(mock_selfie_blocked.call_count, 0)

        await client.aclose()

    async def test_push_messages_counts_one_quota_per_api_call(self) -> None:
        async def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "q_one_per_call.json", monthly_cap=5)
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            public_base_url="https://demo.trycloudflare.com",
            http_client=client,
            quota=quota,
        )

        ok_text = await bot.push_messages(
            "U1",
            [
                {"type": "text", "text": "หนึ่ง"},
                {"type": "text", "text": "สอง"},
                {"type": "text", "text": "สาม"},
            ],
        )
        self.assertTrue(ok_text)
        self.assertEqual(quota.status()["used"], 1)

        img = self.home / "photo.jpg"
        img.write_bytes(b"JPGDATA")
        ok_photo = await bot.send_photo("U1", str(img), caption="รูปจ้า")
        self.assertTrue(ok_photo)
        self.assertEqual(quota.status()["used"], 2)
        await client.aclose()

    async def test_realistic_mode_falls_back_to_free_reply_when_quota_exhausted(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "q_exhausted.json", monthly_cap=1)
        quota.consume(1)  # 0 remaining

        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            burst_mode="realistic",
            http_client=client,
            quota=quota,
        )
        agent = self.sm.get_or_create("line:Uexhaust")
        agent.reply_text = "ฟองหนึ่ง\n\nฟองสอง\n\nฟองสาม"

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.estimate_typing_seconds", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-free-1",
                    "source": {"type": "user", "userId": "Uexhaust"},
                    "message": {"id": "m1", "type": "text", "text": "วันนี้ไปเที่ยวไหนมาบ้าง เล่าให้ฟังละเอียดๆ หน่อยสิ"},
                }]
            })

        reply_calls = [c for c in calls if c[0].endswith("/message/reply")]
        push_calls = [c for c in calls if c[0].endswith("/message/push")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(len(push_calls), 0)
        self.assertEqual(reply_calls[0][1]["replyToken"], "rt-free-1")
        self.assertEqual(
            [m["text"] for m in reply_calls[0][1]["messages"]],
            ["ฟองหนึ่ง", "ฟองสอง", "ฟองสาม"],
        )
        self.assertEqual(quota.status()["used"], 1)
        await client.aclose()

    async def test_realistic_mode_falls_back_to_free_reply_when_quota_partially_insufficient(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "q_partial.json", monthly_cap=2)
        quota.consume(1)  # 1 remaining, 3-bubble reply needs 2 subsequent pushes

        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            burst_mode="realistic",
            http_client=client,
            quota=quota,
        )
        agent = self.sm.get_or_create("line:Upartial")
        agent.reply_text = "ฟองหนึ่ง\n\nฟองสอง\n\nฟองสาม"

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.estimate_typing_seconds", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-free-2",
                    "source": {"type": "user", "userId": "Upartial"},
                    "message": {"id": "m2", "type": "text", "text": "วันนี้ไปเที่ยวไหนมาบ้าง เล่าให้ฟังละเอียดๆ หน่อยสิ"},
                }]
            })

        reply_calls = [c for c in calls if c[0].endswith("/message/reply")]
        push_calls = [c for c in calls if c[0].endswith("/message/push")]
        self.assertEqual(len(reply_calls), 1)
        self.assertEqual(len(push_calls), 0)
        self.assertEqual(reply_calls[0][1]["replyToken"], "rt-free-2")
        self.assertEqual(
            [m["text"] for m in reply_calls[0][1]["messages"]],
            ["ฟองหนึ่ง", "ฟองสอง", "ฟองสาม"],
        )
        self.assertEqual(quota.status()["used"], 1)
        await client.aclose()

    async def test_realistic_mode_expired_token_and_low_quota_bundles_into_one_push(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            body = json.loads(request.content.decode("utf-8"))
            calls.append((url, body))
            if url.endswith("/message/reply"):
                return httpx.Response(400, json={"message": "Invalid reply token"})
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        quota = LinePushQuota(path=self.home / "context" / "q_bundle.json", monthly_cap=1)

        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            burst_mode="realistic",
            http_client=client,
            quota=quota,
        )
        agent = self.sm.get_or_create("line:Ubundle")
        agent.reply_text = "ฟองหนึ่ง\n\nฟองสอง\n\nฟองสาม"

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.estimate_typing_seconds", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-expired",
                    "source": {"type": "user", "userId": "Ubundle"},
                    "message": {"id": "m3", "type": "text", "text": "วันนี้ไปเที่ยวไหนมาบ้าง เล่าให้ฟังละเอียดๆ หน่อยสิ"},
                }]
            })

        push_calls = [c for c in calls if c[0].endswith("/message/push")]
        self.assertEqual(len(push_calls), 1)
        self.assertEqual(
            [m["text"] for m in push_calls[0][1]["messages"]],
            ["ฟองหนึ่ง", "ฟองสอง", "ฟองสาม"],
        )
        self.assertEqual(quota.status()["used"], 1)
        await client.aclose()

    async def test_phase95_bubble_rhythm_collapses_after_two_multi_bubble_turns(self) -> None:
        from herandhim.core.humanize import vary_bubble_rhythm

        # Unit checks on vary_bubble_rhythm
        # After-multi guard: <= 85 chars collapses even after a single 2-bubble turn
        self.assertEqual(vary_bubble_rhythm(["สั้น", "อีกฟอง"], [2]), ["สั้น อีกฟอง"])
        self.assertEqual(vary_bubble_rhythm(["โอเคเลย", "เดี๋ยวไปนะ"], [1, 2, 2]), ["โอเคเลย เดี๋ยวไปนะ"])
        long_a = "วันนี้ไปเดินเล่นแถวชิบูย่ามาคนเยอะมากเลยกว่าจะกลับถึงห้องก็มืดแล้ว"
        long_b = "เดี๋ยวอาบน้ำเสร็จแล้วมาคุยต่อนะ"  # joined len = 98
        # Under is_thai=False (max_collapse_chars=90) stays 2; under is_thai=True (140) collapses on [2, 2]
        self.assertEqual(vary_bubble_rhythm([long_a, long_b], [2]), [long_a, long_b])
        self.assertEqual(vary_bubble_rhythm([long_a, long_b], [2, 2]), [long_a, long_b])
        self.assertEqual(vary_bubble_rhythm([long_a, long_b], [2, 2], is_thai=True), [f"{long_a} {long_b}"])

        # End-to-end LineBot across 4 turns
        sent_batches: list[list[str]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/message/reply"):
                body = json.loads(request.content.decode("utf-8"))
                sent_batches.append([m["text"] for m in body["messages"] if m.get("type") == "text"])
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        agent = self.sm.get_or_create("line:Urhythm")
        long_user_prompt = "วันนี้ไปไหนมาบ้าง เล่าให้ฟังละเอียดๆ หน่อยสิ"
        replies = [
            f"{long_a}\n\n{long_b}",  # turn 1: 98 chars -> 2 bubbles (recent=[])
            f"{long_a}\n\n{long_b}",  # turn 2: 98 chars (>85) -> 2 bubbles (recent=[2])
            "55555 เข้าใจเลย\n\nเอาไว้ก่อนก็ได้นะ เดี๋ยวค่อยกลับมาคุยกันใหม่ตอนว่าง",  # turn 3: <=140 after [2, 2] -> collapse to 1
            f"{long_a}\n\n{long_b}",  # turn 4: recent=[2, 2, 1], not >=3 of last 4 and not [2, 2] -> stays 2
        ]

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
            patch("herandhim.channels.line_bot.maybe_add_typo_correction", side_effect=lambda parts, **kw: parts),
        ):
            for idx, rtext in enumerate(replies, start=1):
                agent.reply_text = rtext
                await bot.handle_webhook_payload({
                    "events": [{
                        "type": "message",
                        "replyToken": f"rt-{idx}",
                        "source": {"type": "user", "userId": "Urhythm"},
                        "message": {"id": f"m-{idx}", "type": "text", "text": f"{long_user_prompt} ({idx})"},
                    }]
                })

        self.assertEqual([len(b) for b in sent_batches], [2, 2, 1, 2])
        self.assertEqual(
            sent_batches[2],
            ["55555 เข้าใจเลย เอาไว้ก่อนก็ได้นะ เดี๋ยวค่อยกลับมาคุยกันใหม่ตอนว่าง"],
        )
        await client.aclose()

    async def test_phase95_sticker_session_cooldown_and_user_sticker_override(self) -> None:
        import random
        from herandhim.core.humanize import DeliveryCadenceTracker, pick_line_sticker

        tracker = DeliveryCadenceTracker()
        rng = random.Random(7)

        # Turn 1: eligible
        s1 = pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1000.0, rng=rng, tracker=tracker)
        self.assertIsNotNone(s1)

        # Turns 2..4: blocked by turn gap (<4) even if time advances
        self.assertIsNone(pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1010.0, rng=rng, tracker=tracker))
        self.assertIsNone(pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1700.0, rng=rng, tracker=tracker))
        self.assertIsNone(pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1710.0, rng=rng, tracker=tracker))

        # Turn 5 with < 600s elapsed since turn 1 (e.g. 1200.0 - 1000.0 = 200s): still blocked by 10-min cooldown
        self.assertIsNone(pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1200.0, rng=rng, tracker=tracker))

        # Turn 6 with >= 4 turns AND >= 600s elapsed: allowed again
        s_ok = pick_line_sticker("คิดถึงนะ", probability=1.0, session_id="s-stk", now=1650.0, rng=rng, tracker=tracker)
        self.assertIsNotNone(s_ok)

        # Immediately on Turn 7, user sends a sticker -> bypasses cooldown
        s_reply = pick_line_sticker(
            "คิดถึงเหมือนกัน",
            probability=1.0,
            session_id="s-stk",
            user_sent_sticker=True,
            now=1660.0,
            rng=rng,
            tracker=tracker,
        )
        self.assertIsNotNone(s_reply)

        # End-to-end LineBot: 2 consecutive text turns don't spam stickers, user sticker event bypasses cooldown
        sent_messages: list[list[dict]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/message/reply"):
                sent_messages.append(json.loads(request.content.decode("utf-8"))["messages"])
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        agent = self.sm.get_or_create("line:Ustkcd")
        agent.reply_text = "คิดถึงนะ"

        import herandhim.core.humanize as humanize_mod
        orig_pick = humanize_mod.pick_line_sticker

        def _always_pick(*args, **kwargs):
            kwargs["probability"] = 1.0
            return orig_pick(*args, **kwargs)

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", side_effect=_always_pick),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-s1",
                    "source": {"type": "user", "userId": "Ustkcd"},
                    "message": {"id": "m1", "type": "text", "text": "คิดถึง"},
                }]
            })
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-s2",
                    "source": {"type": "user", "userId": "Ustkcd"},
                    "message": {"id": "m2", "type": "text", "text": "ทำไรอยู่"},
                }]
            })
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-s3",
                    "source": {"type": "user", "userId": "Ustkcd"},
                    "message": {"id": "s1", "type": "sticker", "packageId": "446", "stickerId": "1988"},
                }]
            })

        self.assertTrue(any(m["type"] == "sticker" for m in sent_messages[0]))
        self.assertFalse(any(m["type"] == "sticker" for m in sent_messages[1]))
        self.assertTrue(any(m["type"] == "sticker" for m in sent_messages[2]))
        await client.aclose()

    async def test_phase95_thai_trailing_emoji_cadence(self) -> None:
        from herandhim.core.humanize import ends_with_emoji, regulate_thai_trailing_emoji

        self.assertTrue(ends_with_emoji("กินข้าวแล้วนะ 😊"))
        self.assertTrue(ends_with_emoji("รักนะ ❤️"))
        self.assertFalse(ends_with_emoji("กินข้าวแล้วนะ"))

        # Under threshold (<2 consecutive emoji turns): keeps casual trailing emoji
        self.assertEqual(
            regulate_thai_trailing_emoji(["เดี๋ยวไปอาบน้ำนะ 😊"], [False, True]),
            ["เดี๋ยวไปอาบน้ำนะ 😊"],
        )
        # After 2 consecutive emoji turns: drops casual trailing emoji
        self.assertEqual(
            regulate_thai_trailing_emoji(["เดี๋ยวไปอาบน้ำนะ 😊", "โอเคเลย ✨"], [True, True]),
            ["เดี๋ยวไปอาบน้ำนะ", "โอเคเลย"],
        )
        # Strong emotions (shy, sulk, big laugh, goodnight) preserve emoji
        self.assertEqual(
            regulate_thai_trailing_emoji(["งื้อ เขินนะ 😳"], [True, True]),
            ["งื้อ เขินนะ 😳"],
        )
        self.assertEqual(
            regulate_thai_trailing_emoji(["ชิ งอนแล้ว 😤"], [True, True]),
            ["ชิ งอนแล้ว 😤"],
        )
        self.assertEqual(
            regulate_thai_trailing_emoji(["5555 ขำไม่ไหว 😂"], [True, True]),
            ["5555 ขำไม่ไหว 😂"],
        )
        self.assertEqual(
            regulate_thai_trailing_emoji(["ฝันดีนะ 🌙"], [True, True]),
            ["ฝันดีนะ 🌙"],
        )

        # End-to-end LineBot across 4 Thai turns
        sent_texts: list[list[str]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/message/reply"):
                body = json.loads(request.content.decode("utf-8"))
                sent_texts.append([m["text"] for m in body["messages"] if m.get("type") == "text"])
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        agent = self.sm.get_or_create("line:Uemoji")
        turn_replies = [
            "กินข้าวแล้วนะ 😊",
            "วันนี้อากาศดีจัง ✨",
            "เดี๋ยวไปอาบน้ำก่อนนะ 💕",  # 3rd casual emoji turn -> dropped
            "อาบเสร็จแล้วจ้า 😊",       # streak reset -> kept again
        ]

        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
            patch("herandhim.channels.line_bot.maybe_add_typo_correction", side_effect=lambda parts, **kw: parts),
        ):
            for idx, rtext in enumerate(turn_replies, start=1):
                agent.reply_text = rtext
                await bot.handle_webhook_payload({
                    "events": [{
                        "type": "message",
                        "replyToken": f"rt-e{idx}",
                        "source": {"type": "user", "userId": "Uemoji"},
                        "message": {"id": f"me-{idx}", "type": "text", "text": f"คุย {idx}"},
                    }]
                })

        self.assertEqual(sent_texts[0], ["กินข้าวแล้วนะ 😊"])
        self.assertEqual(sent_texts[1], ["วันนี้อากาศดีจัง ✨"])
        self.assertEqual(sent_texts[2], ["เดี๋ยวไปอาบน้ำก่อนนะ"])
        self.assertEqual(sent_texts[3], ["อาบเสร็จแล้วจ้า 😊"])
        await client.aclose()

    async def test_phase95_context_aware_reply_pacing_active_vs_cold_busy(self) -> None:
        import random
        import time as _time
        from herandhim.core.humanize import is_cold_or_busy_pacing, reply_delay

        rng = random.Random(123)
        # Active Rally: <=3m gap and free -> 2..7s
        for _ in range(20):
            d_active = reply_delay(
                "โอเคเลย เดี๋ยวไปดูให้นะ",
                availability="free",
                gap_seconds=45.0,
                context_aware=True,
                rng=rng,
            )
            self.assertTrue(2.0 <= d_active <= 7.0, f"Expected 2..7s, got {d_active}")

        # Cold Ping (>15m) and Busy/Sleeping/Light Busy -> 12..22s
        for avail, gap in [("free", 1200.0), ("light_busy", 30.0), ("busy", 30.0), ("commuting", 30.0), ("sleeping", 30.0)]:
            self.assertTrue(is_cold_or_busy_pacing(availability=avail, gap_seconds=gap))
            d_slow = reply_delay(
                "เพิ่งเห็นข้อความอะ เมื่อกี้ติดธุระอยู่",
                availability=avail,
                gap_seconds=gap,
                context_aware=True,
                rng=rng,
            )
            self.assertTrue(12.0 <= d_slow <= 22.0, f"Expected 12..22s for ({avail}, {gap}), got {d_slow}")

        # Crisis / High Distress override -> short pause <= 4s even while sleeping/cold
        self.assertFalse(is_cold_or_busy_pacing(availability="sleeping", gap_seconds=3600.0, skip_long_pause=True))
        d_crisis = reply_delay(
            "เราอยู่ตรงนี้นะ",
            availability="sleeping",
            gap_seconds=3600.0,
            context_aware=True,
            skip_long_pause=True,
            rng=rng,
        )
        self.assertTrue(1.0 <= d_crisis <= 4.0, f"Expected 1..4s on crisis override, got {d_crisis}")

        # End-to-end LineBot pacing & loading animation ordering
        async def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        bot = LineBot(
            session_manager=self.sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )

        # Case 1: Active Rally (last seen 30s ago, free) -> loading starts immediately, sleeps 2..7s, uses replyToken
        events_order_active: list[tuple[str, float | None]] = []
        bot._last_seen["Upace1"] = _time.time() - 30.0
        agent1 = self.sm.get_or_create("line:Upace1")
        agent1._last_life_status = {"availability": "free"}
        agent1.reply_text = "กำลังดูอยู่เลย"

        real_sleep = asyncio.sleep

        async def _fake_loading_1(uid: str, seconds: int = 20) -> None:
            events_order_active.append(("loading", float(seconds)))

        async def _fake_sleep_1(sec: float) -> None:
            await real_sleep(0)
            events_order_active.append(("sleep", float(sec)))

        async def _fake_reply_1(rt: str, msgs: list[dict]) -> bool:
            events_order_active.append(("reply", None))
            return True

        with (
            patch.object(bot, "show_loading_animation", side_effect=_fake_loading_1),
            patch.object(bot, "reply_messages", side_effect=_fake_reply_1),
            patch("herandhim.channels.line_bot.asyncio.sleep", side_effect=_fake_sleep_1),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-active",
                    "source": {"type": "user", "userId": "Upace1"},
                    "message": {"id": "mp1", "type": "text", "text": "ทำไรอยู่"},
                }]
            })

        self.assertEqual(events_order_active[0][0], "loading")
        active_sleeps = [v for k, v in events_order_active if k == "sleep" and v is not None]
        self.assertTrue(len(active_sleeps) >= 1)
        self.assertTrue(1.9 <= sum(active_sleeps) <= 7.1)
        self.assertEqual(events_order_active[-1][0], "reply")

        # Case 2: Cold Ping (>15m ago, free) -> silent wait first, loading near end, total 12..22s, still uses replyToken
        events_order_cold: list[tuple[str, float | None]] = []
        bot._last_seen["Upace2"] = _time.time() - 1200.0
        agent2 = self.sm.get_or_create("line:Upace2")
        agent2._last_life_status = {"availability": "free"}
        agent2.reply_text = "เพิ่งหยิบมือถือขึ้นมาดูอะ"

        async def _fake_loading_2(uid: str, seconds: int = 20) -> None:
            events_order_cold.append(("loading", float(seconds)))

        async def _fake_sleep_2(sec: float) -> None:
            await real_sleep(0)
            events_order_cold.append(("sleep", float(sec)))

        async def _fake_reply_2(rt: str, msgs: list[dict]) -> bool:
            events_order_cold.append(("reply", None))
            return True

        with (
            patch.object(bot, "show_loading_animation", side_effect=_fake_loading_2),
            patch.object(bot, "reply_messages", side_effect=_fake_reply_2),
            patch("herandhim.channels.line_bot.asyncio.sleep", side_effect=_fake_sleep_2),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-cold",
                    "source": {"type": "user", "userId": "Upace2"},
                    "message": {"id": "mp2", "type": "text", "text": "ทักจ้า"},
                }]
            })

        # First action must be the silent idle sleep, THEN loading animation, THEN tail sleep, THEN reply
        self.assertEqual([k for k, _ in events_order_cold], ["sleep", "loading", "sleep", "reply"])
        cold_sleeps = [v for k, v in events_order_cold if k == "sleep" and v is not None]
        self.assertTrue(11.9 <= sum(cold_sleeps) <= 22.1)
        self.assertEqual(bot.quota.status()["used"], 0)

        # Case 3: Busy availability even with short gap -> slow pickup 12..22s, deferred loading
        events_order_busy: list[tuple[str, float | None]] = []
        bot._last_seen["Upace3"] = _time.time() - 20.0
        agent3 = self.sm.get_or_create("line:Upace3")
        agent3._last_life_status = {"availability": "busy"}
        agent3.reply_text = "กำลังเรียนอยู่เลย เดี๋ยวทักกลับนะ"

        async def _fake_loading_3(uid: str, seconds: int = 20) -> None:
            events_order_busy.append(("loading", float(seconds)))

        async def _fake_sleep_3(sec: float) -> None:
            await real_sleep(0)
            events_order_busy.append(("sleep", float(sec)))

        async def _fake_reply_3(rt: str, msgs: list[dict]) -> bool:
            events_order_busy.append(("reply", None))
            return True

        with (
            patch.object(bot, "show_loading_animation", side_effect=_fake_loading_3),
            patch.object(bot, "reply_messages", side_effect=_fake_reply_3),
            patch("herandhim.channels.line_bot.asyncio.sleep", side_effect=_fake_sleep_3),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-busy",
                    "source": {"type": "user", "userId": "Upace3"},
                    "message": {"id": "mp3", "type": "text", "text": "ทำไรอยู่"},
                }]
            })

        self.assertEqual([k for k, _ in events_order_busy], ["sleep", "loading", "sleep", "reply"])
        busy_sleeps = [v for k, v in events_order_busy if k == "sleep" and v is not None]
        self.assertTrue(11.9 <= sum(busy_sleeps) <= 22.1)
        await client.aclose()


if __name__ == "__main__":
    unittest.main()
