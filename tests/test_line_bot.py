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

        payload = {
            "events": [{
                "type": "message",
                "replyToken": "rt-001",
                "source": {"type": "user", "userId": "Uabc123"},
                "message": {"id": "m1", "type": "text", "text": "คิดถึงจัง"},
            }]
        }
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
        ):
            await bot.handle_webhook_payload(payload)
            await asyncio.sleep(0)

        self.assertIn("line:Uabc123", self.agents)
        self.assertEqual(self.agents["line:Uabc123"].received_inputs, ["คิดถึงจัง"])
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
                    "message": {"id": "m1", "type": "text", "text": "ทัก"},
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
                    "message": {"id": "m2", "type": "text", "text": "ทัก"},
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
                    "message": {"id": "m3", "type": "text", "text": "ทัก"},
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


if __name__ == "__main__":
    unittest.main()
