"""Unit & integration tests for Natural Bubble Rhythm & Anti-Forced-2-Bubble."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from herandhim import config, onboard
from herandhim.channels.line_bot import LineBot
from herandhim.core.agent import Agent
from herandhim.core.humanize import DeliveryCadenceTracker, vary_bubble_rhythm
from herandhim.core.llm.base import LLMProvider
from herandhim.core.storage import StorageManager
from herandhim.core.thai_style import (
    build_thai_rhythm_directive,
    count_recent_multi_bubble_turns,
    is_short_or_closing_user_turn,
    load_thai_soul_template,
)
from herandhim.scheduler.proactive import (
    ProactiveCandidate,
    ProactiveMessenger,
    _build_prompt,
)
from herandhim.session_manager import SessionManager


class _FakeProvider(LLMProvider):
    def __init__(self, reply: str = "โอเคเลย") -> None:
        self.reply = reply
        self.seen_system_prompts: list[str] = []

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        from unittest.mock import MagicMock

        sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        self.seen_system_prompts.append(sys_txt)
        return MagicMock(
            choices=[
                MagicMock(
                    message=MagicMock(
                        content=self.reply,
                        tool_calls=None,
                        model_dump=lambda: {"role": "assistant", "content": self.reply},
                    )
                )
            ]
        )


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERANDHIM_HOME", str(home))
    config.reset()
    StorageManager.reset_for_tests()
    yield home
    StorageManager.reset_for_tests()
    config.reset()


def _write_cfg(home: Path, data: dict) -> None:
    cfg_path = home / "herandhim.json"
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    config.load(str(cfg_path), force=True)


# ── 1. count_recent_multi_bubble_turns ───────────────────────────────────────


def test_count_recent_multi_bubble_turns_streak_window_and_tool_calls():
    msgs = [
        {"role": "assistant", "content": "ฟองหนึ่ง\n\nฟองสอง"},
        {"role": "user", "content": "อืม"},
        {"role": "assistant", "content": "ตอบฟองเดียวจ้า"},
        {"role": "user", "content": "แล้วไงต่อ"},
        {"role": "assistant", "content": "กำลังเช็กให้", "tool_calls": [{"id": "tc1"}]},
        {"role": "tool", "tool_call_id": "tc1", "content": "ok"},
        {"role": "assistant", "content": "รีแอคหนึ่ง\n\nต่อด้วยฟองสอง"},
        {"role": "user", "content": "จริงดิ"},
        {"role": "assistant", "content": "จริงสิ\n\nไม่เชื่อลองดูเลย"},
    ]
    consec, in_win = count_recent_multi_bubble_turns(msgs, window=5)
    assert consec == 2
    assert in_win == 3

    # Trailing tool_calls message should not break or inflate counts
    msgs_with_trailing_tool = msgs + [
        {"role": "assistant", "content": "คิดแป๊บ\n\nขอเช็กก่อน", "tool_calls": [{"id": "tc2"}]},
    ]
    assert count_recent_multi_bubble_turns(msgs_with_trailing_tool, window=5) == (2, 3)

    # Window=2 sees only the latest 2 non-tool assistant replies
    assert count_recent_multi_bubble_turns(msgs, window=2) == (2, 2)

    # Single bubble at the end resets consecutive streak to 0
    msgs_single_end = msgs + [{"role": "assistant", "content": "โอเคเลย"}]
    assert count_recent_multi_bubble_turns(msgs_single_end, window=5) == (0, 3)
    assert count_recent_multi_bubble_turns([], window=5) == (0, 0)
    assert count_recent_multi_bubble_turns(msgs, window=0) == (0, 0)


# ── 2. is_short_or_closing_user_turn ─────────────────────────────────────────


def test_is_short_or_closing_user_turn_thai_cases():
    for short_or_closing in (
        "โอเคค",
        "หายแล้วๆ",
        "ฝันดี",
        "นั้นสินะ",
        "อืม",
        "ครับ",
        "ค่ะ",
        "ได้ๆ",
        "โอเค เดี๋ยวพรุ่งนี้ค่อยคุยกันต่อนะ ฝันดี",
    ):
        assert is_short_or_closing_user_turn(short_or_closing) is True, short_or_closing

    for long_or_question in (
        "วันนี้ไปเจออะไรมาบ้าง เล่าให้ฟังหน่อยสิ",
        "ทำไมช่วงนี้ถึงรู้สึกเหนื่อยง่ายจังเลยนะ มีเรื่องเครียดเหรอ",
        "เมื่อกี้เดินผ่านร้านเค้กแถวสถานีแล้วนึกถึงเธอเลย วันนี้ที่โน่นหนาวมากมั้ย",
        "โอเค แล้วพรุ่งนี้เธอว่างกี่โมงอะ?",
        "",
    ):
        assert is_short_or_closing_user_turn(long_or_question) is False, long_or_question


# ── 3. build_thai_rhythm_directive & Agent integration ───────────────────────


def test_build_thai_rhythm_directive_single_bubble_steering_and_distress_override():
    d_streak = build_thai_rhythm_directive(0, consecutive_multi_bubbles=1)
    assert "1 ฟองเดียวเท่านั้น (ห้ามขึ้นย่อหน้าใหม่ / ห้ามมีบรรทัดว่าง)" in d_streak

    d_short_user = build_thai_rhythm_directive(0, user_text="โอเคค")
    assert "1 ฟองเดียวเท่านั้น (ห้ามขึ้นย่อหน้าใหม่ / ห้ามมีบรรทัดว่าง)" in d_short_user

    d_window = build_thai_rhythm_directive(0, recent_multi_bubble_count=2)
    assert "1 ฟองเดียวเท่านั้น (ห้ามขึ้นย่อหน้าใหม่ / ห้ามมีบรรทัดว่าง)" in d_window

    d_default = build_thai_rhythm_directive(
        0,
        consecutive_multi_bubbles=0,
        recent_multi_bubble_count=0,
        user_text="วันนี้ไปเจออะไรมาบ้าง เล่าให้ฟังหน่อยสิ",
    )
    assert "1 ฟองเป็นค่าเริ่มต้น" in d_default
    assert "1 ฟองเดียวเท่านั้น" not in d_default

    d_distress = build_thai_rhythm_directive(
        0,
        consecutive_multi_bubbles=2,
        user_text="โอเคค",
        user_high_distress=True,
    )
    assert "1 ฟองเดียวเท่านั้น" not in d_distress


def test_agent_volatile_injects_hard_single_bubble_from_history(isolated_home: Path):
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {"userLanguage": "th", "companionName": "Inoue Shiori"},
        "persona": {"timezone": "Asia/Bangkok"},
    })
    ctx = isolated_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    (ctx / "soul" / "SOUL.md").write_text(load_thai_soul_template(), encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("นักศึกษาที่โตเกียว", encoding="utf-8")

    agent = Agent(
        provider=_FakeProvider(),
        session_id="line:rhythm-steer",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )
    agent.messages.extend([
        {"role": "user", "content": "วันนี้ไปเที่ยวไหนมา เล่าให้ฟังหน่อยสิ"},
        {"role": "assistant", "content": "ไปเดินแถวชิบูย่ามา\n\nคนเยอะมากเลยวันนี้"},
        {"role": "user", "content": "เหนื่อยแย่เลยดิ แล้วได้กินอะไรอร่อยๆ มั้ย"},
    ])
    volatile = agent._build_volatile_context()
    assert "1 ฟองเดียวเท่านั้น (ห้ามขึ้นย่อหน้าใหม่ / ห้ามมีบรรทัดว่าง)" in volatile


# ── 4. vary_bubble_rhythm & DeliveryCadenceTracker ───────────────────────────


def test_vary_bubble_rhythm_thai_log_examples_rolling_ratio_clean_join_and_codeblock():
    tracker = DeliveryCadenceTracker()
    for cnt in (1, 2, 2, 1, 2):
        tracker.record_turn_delivery("s1", bubble_count=cnt, ended_with_emoji=False)
    # maxlen upgraded from 3 to 5
    assert tracker.recent_bubble_counts("s1") == [1, 2, 2, 1, 2]

    # Real log 95-135 char Thai replies collapse when is_thai=True
    p1 = "55555 เข้าใจเลย งั้นพักเรื่องงานไว้ก่อนดีกว่านะ"
    p2 = "เอาไว้ก่อนก็ได้นะ เดี๋ยวค่อยกลับมาคุยกันใหม่ตอนว่างก็ได้เลย"
    assert 95 <= len(p1) + 1 + len(p2) <= 135
    assert vary_bubble_rhythm([p1, p2], [2, 2], is_thai=True) == [f"{p1} {p2}"]

    q1 = "ได้เลย ได้เลย เดี๋ยวถ้าออกมาหน้าตาดีจะส่งให้ดู แต่อย่าเพิ่งหวังมากนะ 555"
    q2 = "ถ้าไหม้ล่ะก็ห้ามหัวเราะล่ะ"
    assert 95 <= len(q1) + 1 + len(q2) <= 135
    assert vary_bubble_rhythm([q1, q2], [2, 2], is_thai=True) == [f"{q1} {q2}"]

    # Rolling ratio guard: [2, 2, 1, 2] -> >=3 of last 4 are >=2 -> collapse up to 170 chars
    r1 = "วันนี้ไปเดินดูของแถวสถานีมาเพลินมากเลย ได้ขนมปังอบใหม่มาด้วยแหละ"
    r2 = "เดี๋ยวชงชาร้อนๆ แล้วค่อยนั่งกินไปดูซีรีส์ไปด้วยกันสักตอนนะ"
    assert 120 < len(r1) + 1 + len(r2) <= 170
    assert vary_bubble_rhythm([r1, r2], [2, 2, 1, 2], is_thai=True) == [f"{r1} {r2}"]

    # Short-user guard collapses <= 110 chars even with empty history
    assert vary_bubble_rhythm([p1, "โอเคน้า"], [], is_thai=True, user_short_turn=True) == [
        f"{p1} โอเคน้า"
    ]

    # Clean join strips duplicate trailing emoji from earlier bubble when final bubble ends with emoji
    joined = vary_bubble_rhythm(
        ["โอเคเลย 😊", "เดี๋ยวคุยกันนะ 💕"],
        [2],
        is_thai=True,
    )
    assert joined == ["โอเคเลย เดี๋ยวคุยกันนะ 💕"]

    # Code blocks must never be collapsed
    code_parts = ["ลองโค้ดนี้นะ", "```python\nprint('hi')\n```"]
    assert vary_bubble_rhythm(code_parts, [2, 2], is_thai=True, user_short_turn=True) == code_parts


# ── 5. LineBot History Sync ──────────────────────────────────────────────────


def test_line_bot_history_sync_updates_agent_messages_on_collapse(isolated_home: Path):
    _write_cfg(isolated_home, {"channels": {"line": {}}, "agent": {"language": "th"}})

    async def _run() -> None:
        async def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        save_calls = 0

        class _SyncAgent:
            def __init__(self, sid: str) -> None:
                self.session_id = sid
                self.soul_instruction = "soul"
                self.persona_instruction = "persona"
                self.messages = [{"role": "system", "content": "sys"}]
                self.memory = type("Mem", (), {})()

            def consume_attachments(self):
                return []

            def chat(self, user_input):
                self.messages.append({"role": "user", "content": user_input})
                reply = "โอเค ไม่เป็นไร ทำงานก่อนได้เลย\n\nเราก็ยังไม่ไปไหน รออยู่ตรงนี้น้าา"
                self.messages.append({"role": "assistant", "content": reply})
                return reply

            def _save(self):
                nonlocal save_calls
                save_calls += 1

        sm = SessionManager(agent_factory=_SyncAgent, max_concurrent=2)
        bot = LineBot(
            session_manager=sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
            patch("herandhim.channels.line_bot.maybe_add_typo_correction", side_effect=lambda parts, **kw: parts),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-sync-1",
                    "source": {"type": "user", "userId": "Usync"},
                    "message": {"id": "m-sync-1", "type": "text", "text": "โอเคค"},
                }]
            })

        agent = sm.get("line:Usync")
        assert agent is not None
        last_assistant = [m for m in agent.messages if m.get("role") == "assistant"][-1]
        assert "\n\n" not in last_assistant["content"]
        assert last_assistant["content"] == "โอเค ไม่เป็นไร ทำงานก่อนได้เลย เราก็ยังไม่ไปไหน รออยู่ตรงนี้น้าา"
        assert save_calls == 1
        await client.aclose()

    asyncio.run(_run())


def test_line_bot_crisis_or_distress_preserves_bubbles(isolated_home: Path):
    _write_cfg(isolated_home, {"channels": {"line": {}}, "agent": {"language": "th"}})

    async def _run() -> None:
        sent_batches: list[list[str]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/message/reply"):
                body = json.loads(request.content.decode("utf-8"))
                sent_batches.append([m["text"] for m in body["messages"] if m.get("type") == "text"])
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

        class _DistressAgent:
            def __init__(self, sid: str) -> None:
                self.session_id = sid
                self.soul_instruction = "soul"
                self.persona_instruction = "persona"
                self.messages = [{"role": "system", "content": "sys"}]
                self.memory = type("Mem", (), {})()
                self._last_user_high_distress = True

            def consume_attachments(self):
                return []

            def chat(self, user_input):
                self.messages.append({"role": "user", "content": user_input})
                reply = "เราอยู่ตรงนี้นะ\n\nค่อยๆ หายใจเข้าออกลึกๆ ก่อน"
                self.messages.append({"role": "assistant", "content": reply})
                return reply

        sm = SessionManager(agent_factory=_DistressAgent, max_concurrent=2)
        bot = LineBot(
            session_manager=sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        with (
            patch("herandhim.channels.line_bot.reply_delay", return_value=0.0),
            patch("herandhim.channels.line_bot.pick_line_sticker", return_value=None),
            patch("herandhim.channels.line_bot.maybe_add_typo_correction", side_effect=lambda parts, **kw: parts),
        ):
            await bot.handle_webhook_payload({
                "events": [{
                    "type": "message",
                    "replyToken": "rt-distress",
                    "source": {"type": "user", "userId": "Udistress"},
                    "message": {"id": "m-distress", "type": "text", "text": "ไม่ไหวแล้ว"},
                }]
            })

        assert sent_batches == [["เราอยู่ตรงนี้นะ", "ค่อยๆ หายใจเข้าออกลึกๆ ก่อน"]]
        await client.aclose()

    asyncio.run(_run())


# ── 6. Static Prompts & Proactive Prompt / Cadence Tracking ──────────────────


def test_static_and_proactive_prompts_default_to_single_bubble(isolated_home: Path, tmp_path: Path):
    soul_th = load_thai_soul_template()
    assert "ค่าเริ่มต้นคือตอบ 1 ฟองเดียวจบ" in soul_th
    assert "ห้ามแต่งประโยคแถมเพียงเพื่อจะส่ง 2 ฟอง" in soul_th

    onboard._generate_persona_file(
        {
            "userName": "เปเปอร์",
            "userLanguage": "th",
            "userCountry": "TH",
            "companionName": "Inoue Shiori",
            "companionGender": "female",
            "companionCountry": "JP",
            "companionRegion": "Tokyo",
            "companionOccupation": "student",
            "archetype": "witty",
            "dynamic": "partners",
            "tone": "casual",
            "stress": "listen",
            "deepTalk": "everyday",
            "traits": ["playful"],
        },
        str(tmp_path),
    )
    persona = (tmp_path / "persona" / "persona.md").read_text(encoding="utf-8")
    assert "ค่าเริ่มต้นคือตอบ 1 ฟองเดียวจบ" in persona

    _write_cfg(isolated_home, {"agent": {"language": "th"}, "companion": {"userLanguage": "th"}})
    p_th = _build_prompt(datetime(2026, 12, 18, 9, 0), {})
    assert "ค่าเริ่มต้นคือส่ง 1 ฟองสั้นๆ จบในย่อหน้าเดียว" in p_th

    _write_cfg(isolated_home, {"agent": {"language": "en"}, "companion": {"userLanguage": "en"}})
    p_en = _build_prompt(datetime(2026, 12, 18, 9, 0), {})
    assert "default to 1 short paragraph" in p_en

    _write_cfg(isolated_home, {"agent": {"language": "zh"}, "companion": {"userLanguage": "zh"}})
    p_zh = _build_prompt(datetime(2026, 12, 18, 9, 0), {})
    assert "默认发1段短消息" in p_zh


def test_proactive_line_delivery_collapses_short_and_records_cadence(isolated_home: Path):
    _write_cfg(isolated_home, {
        "agent": {"language": "th"},
        "companion": {"userLanguage": "th"},
        "proactive": {"enabled": True, "lineUserId": "Uproactive"},
    })

    async def _run() -> None:
        sent_payloads: list[dict] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/message/push"):
                sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

        class _ProAgent:
            def __init__(self, sid: str) -> None:
                self.session_id = sid
                self.messages = [{"role": "system", "content": "sys"}]
                self.memory = type("Mem", (), {})()

            def chat_proactive(self, prompt: str) -> str:
                reply = "มอนิ่งน้า ☀️\n\nวันนี้อากาศดีจัง"
                self.messages.append({"role": "assistant", "content": reply})
                return reply

        sm = SessionManager(agent_factory=_ProAgent, max_concurrent=2)
        bot = LineBot(
            session_manager=sm,
            channel_secret="sec",
            channel_access_token="tok",
            http_client=client,
        )
        pm = ProactiveMessenger(session_manager=sm, line_bot=bot)

        ok = await pm._generate_and_send(
            "Uproactive",
            datetime(2026, 12, 18, 9, 30),
            channel="line",
            candidate=ProactiveCandidate(
                id="c1",
                source="thought_of_you",
                topic="morning",
                prompt_hint="Say good morning naturally.",
                priority=70,
            ),
        )
        assert ok is True
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["messages"] == [{"type": "text", "text": "มอนิ่งน้า ☀️ วันนี้อากาศดีจัง"}]

        # Assistant history synced without \n\n and cadence tracker recorded 1 bubble + emoji
        agent = sm.get("line:Uproactive")
        assert agent is not None
        assert agent.messages[-1]["content"] == "มอนิ่งน้า ☀️ วันนี้อากาศดีจัง"
        assert bot._delivery_cadence.recent_bubble_counts("line:Uproactive") == [1]
        assert bot._delivery_cadence.recent_emoji_endings("line:Uproactive") == [False]
        await client.aclose()

    asyncio.run(_run())
