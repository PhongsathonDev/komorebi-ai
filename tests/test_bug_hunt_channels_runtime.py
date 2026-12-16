"""Phase 4 regression tests for multi-channel runtime wiring, SEAM-06 cross-channel sync,
LINE Bot debounce/quota/voice/sticker hardening, WebSocket /ws/chat, and Windows CLI/service.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from herandhim import companion, config, doctor, server, windows_service
from herandhim.channels.line_bot import LineBot, LinePushQuota
from herandhim.core import tts
from herandhim.core.llm.base import LLMProvider
from herandhim.core.llm.response import MockChoice, MockMessage, MockResponse
from herandhim.core.persistent_agent import PersistentAgent
from herandhim.core.session_store import SessionStore
from herandhim.session_manager import SessionManager
from herandhim.web import app as web_app_module


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


class _StubProvider(LLMProvider):
    model_name = "stub-model"
    supports_images = False

    def __init__(self, reply: str = "โอเคเลย") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        self.calls.append(messages)
        return MockResponse(
            choices=[MockChoice(message=MockMessage(content=self.reply, tool_calls=None))],
        )


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERANDHIM_HOME", str(tmp_path))
    monkeypatch.setattr(config, "_HERANDHIM_BASE", tmp_path)
    config._configs.clear()
    config._config_paths.clear()
    web_app_module._agents.clear()
    web_app_module._active_bots.clear()
    web_app_module._initialized_users.clear()
    web_app_module._provider = None
    web_app_module._fastapi_app = None
    monkeypatch.setattr(server, "_session_manager", None)
    monkeypatch.setattr(server, "_cron_scheduler", None)
    monkeypatch.setattr(server, "_global_scheduler", None)
    monkeypatch.setattr(server, "_proactive_messenger", None)
    monkeypatch.setattr(server, "_selfie_scheduler", None)
    monkeypatch.setattr(server, "_active_provider", None)
    monkeypatch.setattr(server, "_shared_rag", None)
    yield tmp_path
    web_app_module._agents.clear()
    web_app_module._active_bots.clear()


# ── BUG-019: SEAM-06 Cross-channel shared stores & disk sync ─────────────────


def test_web_setup_companion_and_default_share_companion_stores(tmp_path):
    """Web onboarding (and fresh installs) must share companion stores across Web & LINE."""
    assert config.per_group_isolation() is False

    companion.apply_choices({
        "userName": "บอม",
        "userGender": "male",
        "userAge": "26-35",
        "userCountry": "TH",
        "userLanguage": "th",
        "companionName": "โคมิ",
        "companionGender": "female",
        "companionAge": "26-35",
        "companionOccupation": "designer",
        "companionCountry": "TH",
        "archetype": "healer",
        "dynamic": "romance",
        "tone": "sweet",
        "proactivity": "attentive",
        "stress": "listen",
        "deepTalk": "emotions",
        "traits": ["warm", "playful", "loyal"],
        "relationshipStartMode": "just_met",
        "relationshipPacing": "balanced",
    })
    assert config.per_group_isolation() is False

    provider = _StubProvider()
    store = SessionStore()
    web_agent = PersistentAgent(provider=provider, store=store, session_id="web:dashboard")
    line_agent = PersistentAgent(provider=provider, store=store, session_id="line:U123")

    assert Path(web_agent.memory.storage._memory_file).resolve() == Path(
        line_agent.memory.storage._memory_file
    ).resolve()
    assert Path(web_agent.memory.relationship._path).resolve() == Path(
        line_agent.memory.relationship._path
    ).resolve()

    # Mutate via LINE agent -> Web agent must observe updates without clobbering!
    line_agent.memory.remember("ชาเขียว", key="favorite_drink")
    line_agent.memory.relationship.update_from_sentiment("positive", 0.9, today="2026-12-16")
    line_agent.memory.emotion_state.apply_stimulus("warmth", 0.35, reason="sweet chat")
    line_agent.memory.conflict.trigger_rupture("late_reply", "ghosted", severity=1, stage="dating")
    line_agent.memory.milestones.set_dating_anniversary("2026-12-16")
    line_agent.memory.narrative_arcs.open_arc(title="สอบปลายภาค", owner="user", stage_note="เตรียมตัวสอบ")
    line_agent.memory.soul_crystals.queue_candidate("ชอบฝนตกด้วยกัน", "โมเมนต์พิเศษ", 0.9)
    line_agent.memory.attunement.update_current_read({"tone": "warm", "emotion": "happy"})
    line_agent.memory.remember_companion_fact("pet", "แมวส้มชื่อส้มจี๊ด")

    assert web_agent.memory.storage.get("favorite_drink") == "ชาเขียว"
    assert web_agent.memory.relationship.get_progression_state()["active_day_count"] == 1
    assert web_agent.memory.emotion_state.decay()["warmth"] > 0.65
    assert web_agent.memory.conflict.is_active() is True
    assert web_agent.memory.milestones.get_data().get("dating_anniversary") == "2026-12-16"
    assert any(a.title == "สอบปลายภาค" for a in web_agent.memory.narrative_arcs.list_all())
    assert len(web_agent.memory.soul_crystals.list_candidates()) == 1
    assert web_agent.memory.attunement.get_current_read().tone == "warm"
    assert web_agent.memory.get_companion_fact("pet") == "แมวส้มชื่อส้มจี๊ด"

    # Web agent updating relationship must NOT clobber LINE agent's active day
    web_agent.memory.relationship.update_from_sentiment("positive", 0.8, today="2026-12-17")
    prog = line_agent.memory.relationship.get_progression_state()
    assert prog["active_days"] == ["2026-12-16", "2026-12-17"]


# ── BUG-020: SEAM-06 Web -> SessionManager propagation & LineBot reload ──────


def test_web_identity_and_config_save_propagate_to_session_manager(tmp_path, monkeypatch):
    """Editing SOUL/setup/config in web app must reload SessionManager & LineBot."""
    provider = _StubProvider()
    sm = SessionManager(
        agent_factory=lambda sid: PersistentAgent(provider=provider, store=SessionStore(), session_id=sid),
    )
    monkeypatch.setattr(server, "_session_manager", sm)
    monkeypatch.setattr(server, "_active_provider", provider)
    line_agent = sm.get_or_create("line:U999")

    cfg_path = tmp_path / "herandhim.json"
    cfg_path.write_text(
        json.dumps({
            "llm": {"provider": "ollama"},
            "channels": {
                "line": {
                    "channelSecret": "old_secret_123",
                    "channelAccessToken": "old_tok_123",
                    "textDebounceSec": 1.8,
                }
            },
        }),
        encoding="utf-8",
    )
    config.load(str(cfg_path), force=True)

    app = web_app_module.create_app(provider, build_provider_fn=lambda: provider)
    fake_line_bot = LineBot(
        session_manager=sm,
        channel_secret="old_secret_123",
        channel_access_token="old_tok_123",
    )
    fake_line_bot.stop_async = AsyncMock()
    web_app_module._active_bots.append(fake_line_bot)
    app.state.line_bot = fake_line_bot

    client = TestClient(app)

    # 1. Save SOUL.md even when web agent wasn't initialized yet -> SessionManager agent must reload!
    res_soul = client.post("/api/identity/soul", json={"content": "# Soul\nฉันคือสายฝนผู้ใจดี"})
    assert res_soul.status_code == 200
    assert "สายฝนผู้ใจดี" in line_agent.soul_instruction
    assert "สายฝนผู้ใจดี" in line_agent.messages[0]["content"]

    # 2. Save config updating channels.line -> must stop old LineBot & report real start status
    monkeypatch.setenv("HERANDHIM_BOTS_DISABLED", "1")
    res_cfg = client.post(
        "/api/config",
        json={
            "patch": {
                "channels": {
                    "line": {
                        "channelSecret": "new_secret_456",
                        "textDebounceSec": 0.5,
                    }
                }
            }
        },
    )
    assert res_cfg.status_code == 200
    assert fake_line_bot.stop_async.await_count == 1
    assert app.state.line_bot is None
    # With HERANDHIM_BOTS_DISABLED=1, channelsStarted must NOT falsely claim "line" started!
    assert "line" not in res_cfg.json()["channelsStarted"]

    # 3. Companion setup save invalidates active SessionManager sessions so language/persona refresh
    res_setup = client.post(
        "/api/setup/companion",
        json={
            "choices": {
                "userName": "เอ",
                "userGender": "male",
                "userAge": "26-35",
                "userCountry": "TH",
                "userLanguage": "th",
                "companionName": "น้ำใส",
                "companionGender": "female",
                "companionAge": "26-35",
                "companionOccupation": "artist",
                "companionCountry": "TH",
                "archetype": "healer",
                "dynamic": "romance",
                "tone": "sweet",
                "proactivity": "attentive",
                "stress": "listen",
                "deepTalk": "emotions",
                "traits": ["warm", "playful", "loyal"],
            }
        },
    )
    assert res_setup.status_code == 200
    assert sm.get("line:U999") is None


# ── BUG-021: LINE debounce replyToken, realistic burst quota, OGG & lock ─────


def test_line_debounce_uses_latest_reply_token_and_realistic_burst_respects_quota(tmp_path):
    """Cross-buffer debounce must keep newest replyToken, realistic burst must not drop bubbles on expired rt, and OGG without m4a fallback returns False."""
    asyncio.run(_run_line_debounce_and_burst_test(tmp_path))


async def _run_line_debounce_and_burst_test(tmp_path):
    cfg_file = tmp_path / "herandhim.json"
    cfg_file.write_text(json.dumps({"agent": {"language": "th"}, "channels": {"line": {"sendStickers": False}}}), encoding="utf-8")
    config.load(str(cfg_file), force=True)

    calls: list[tuple[str, dict]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/content" in url:
            return httpx.Response(200, content=b"IMG", headers={"content-type": "image/jpeg"})
        body = json.loads(request.content.decode("utf-8"))
        calls.append((url, body))
        if url.endswith("/message/reply"):
            return httpx.Response(400, json={"message": "Invalid reply token"})
        return httpx.Response(200, json={})

    class _FakeAgent:
        soul_instruction = "soul"
        persona_instruction = "persona"
        provider = _StubProvider()
        loaded_skill_names = set()
        messages = [{"role": "system", "content": "sys"}]

        def consume_attachments(self):
            return []

        def chat(self, inp):
            return "ฟองหนึ่ง\n\nฟองสอง\n\nฟองสาม"

    sm = SessionManager(agent_factory=lambda sid: _FakeAgent())
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    # Cap = 2: 3 bubbles cannot all be pushed if replyToken is expired -> must fall back to economy (or fit cap) without dropping mid-sentence!
    quota = LinePushQuota(path=tmp_path / "context" / "q.json", monthly_cap=2)
    bot = LineBot(
        session_manager=sm,
        channel_secret="sec",
        channel_access_token="tok",
        public_base_url="https://example.trycloudflare.com",
        image_debounce_sec=0.05,
        text_debounce_sec=0.15,
        burst_mode="realistic",
        http_client=client,
        quota=quota,
    )

    with (
        patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
        patch("herandhim.channels.line_bot.estimate_typing_seconds", return_value=0.0),
    ):
        # Text arrives first (rt-old), then image arrives 10ms later (rt-new), image timer fires at 0.05s BEFORE text timer!
        await bot.handle_webhook_payload({
            "events": [{
                "type": "message",
                "replyToken": "rt-old",
                "source": {"type": "user", "userId": "U1"},
                "message": {"id": "t1", "type": "text", "text": "ดูรูปนี้สิ"},
            }]
        })
        await asyncio.sleep(0.01)
        await bot.handle_webhook_payload({
            "events": [{
                "type": "message",
                "replyToken": "rt-new",
                "source": {"type": "user", "userId": "U1"},
                "message": {"id": "i1", "type": "image"},
            }]
        })
        await asyncio.sleep(0.15)

    reply_attempts = [b for u, b in calls if u.endswith("/message/reply")]
    assert len(reply_attempts) >= 1
    assert reply_attempts[0]["replyToken"] == "rt-new"

    # Reply API failed -> fallback push must deliver ALL text without silently dropping bubble 3 due to exhausted cap!
    push_calls = [b for u, b in calls if u.endswith("/message/push")]
    pushed_texts = [m["text"] for b in push_calls for m in b.get("messages", []) if m.get("type") == "text"]
    joined = "\n\n".join(pushed_texts)
    assert "ฟองหนึ่ง" in joined and "ฟองสอง" in joined and "ฟองสาม" in joined
    assert quota.status()["used"] <= 2

    # OGG voice without ffmpeg must return False (not register unsupported audio/ogg)
    with patch("herandhim.channels.line_bot._audio_to_m4a", return_value=None):
        ok_ogg = await bot.send_voice_bytes("U1", b"OggS...", "ogg")
        assert ok_ogg is False

    await bot.stop_async()
    await client.aclose()


def test_tts_edge_voice_handles_thai_locale_variants(tmp_path):
    cfg_file = tmp_path / "herandhim.json"
    cfg_file.write_text(json.dumps({"agent": {"language": "th-TH"}, "companion": {"gender": "female"}}), encoding="utf-8")
    config.load(str(cfg_file), force=True)
    assert "Premwadee" in tts.resolve_edge_voice("hello")


# ── BUG-022: WebSocket /ws/chat commands work before LLM key configured ─────


def test_ws_chat_status_and_clear_work_without_provider(tmp_path):
    app = web_app_module.create_app(None)
    client = TestClient(app)

    store = SessionStore()
    store.save("web:dashboard", [{"role": "user", "content": "hi"}])

    with client.websocket_connect("/ws/chat") as ws:
        ws.send_text("/status")
        st_resp = ws.receive_json()
        assert st_resp["type"] == "response"
        assert "providerReady" in st_resp["content"]

        ws.send_text("/clear")
        clr_resp = ws.receive_json()
        assert clr_resp["type"] == "response"
        assert "cleared" in clr_resp["content"].lower()

    assert store.load("web:dashboard") == []


# ── BUG-023: Doctor provider aliases, Windows Service XML & CLI UTF-8 ────────


def test_doctor_supports_provider_aliases_and_windows_xml_valid(tmp_path, monkeypatch):
    cfg_file = tmp_path / "herandhim.json"
    cfg_file.write_text(
        json.dumps({"llm": {"provider": "xai", "grok": {"apiKey": "xai-key-12345"}}}),
        encoding="utf-8",
    )
    config.load(str(cfg_file), force=True)

    with patch("herandhim.windows_service.service_status", return_value={"installed": False, "status": "not_installed"}):
        report = doctor.run_doctor()
    llm_check = next(c for c in report["checks"] if c["name"] == "llm_primary")
    assert llm_check["status"] == "pass", llm_check

    xml_text = windows_service.build_task_xml(
        task_name="HerAndHimTest",
        python_exe=r"C:\Python311\python.exe",
        working_dir=str(tmp_path),
        config_path=str(cfg_file),
        user_id="DOMAIN\\User",
    )
    assert 'version="1.3"' in xml_text
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml_text
    assert '--config "' in xml_text


def test_cli_thai_stdout_does_not_crash_on_cp1252_console(tmp_path):
    """CLI commands printing Thai text must not raise UnicodeEncodeError when PYTHONIOENCODING is unset."""
    thai_dir = tmp_path / "บ้านโคมิ"
    thai_dir.mkdir(parents=True, exist_ok=True)
    cfg = thai_dir / "herandhim.json"
    cfg.write_text(json.dumps({"llm": {"provider": "ollama"}}, ensure_ascii=False), encoding="utf-8")

    env = dict(os.environ)
    env["HERANDHIM_HOME"] = str(thai_dir)
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)

    proc = subprocess.run(
        [sys.executable, "-m", "herandhim", "doctor", "--json"],
        env=env,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    parsed = json.loads(proc.stdout.decode("utf-8"))
    assert parsed["ok"] is True


def test_legacy_relationship_json_without_start_mode_loads_without_recursion(tmp_path):
    """Legacy pre-Phase-4 relationship.json lacking start_mode/dating_confirmed must not recurse."""
    from herandhim.core.memory.emotional_graph import RelationshipStore

    legacy_high = tmp_path / "rel_high" / "relationship.json"
    legacy_high.parent.mkdir(parents=True, exist_ok=True)
    legacy_high.write_text(
        json.dumps({d: 60.0 for d in RelationshipStore.DIMENSIONS}),
        encoding="utf-8",
    )
    store_high = RelationshipStore(str(legacy_high.parent))
    assert store_high.get_closeness() >= 50.0
    assert store_high.get_stage() == "dating"

    legacy_low = tmp_path / "rel_low" / "relationship.json"
    legacy_low.parent.mkdir(parents=True, exist_ok=True)
    legacy_low.write_text(
        json.dumps({d: 20.0 for d in RelationshipStore.DIMENSIONS}),
        encoding="utf-8",
    )
    store_low = RelationshipStore(str(legacy_low.parent))
    assert store_low.get_closeness() == 20.0
    assert store_low.get_stage() == "just_met"
