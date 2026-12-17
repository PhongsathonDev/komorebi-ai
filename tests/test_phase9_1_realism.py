"""Unit tests for Phase 9.1: Leak cleanup, tag/CJK/English filtering, and pure Thai Soul."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from herandhim import config, onboard
from herandhim.channels.line_bot import _clean_response
from herandhim.core.agent import Agent, _ThaiStreamSanitizer
from herandhim.core.llm.base import LLMProvider
from herandhim.core.thai_style import (
    clean_thai_ai_slop,
    is_legacy_chinese_soul,
    load_thai_soul_template,
    should_preserve_cjk,
    strip_leaked_markup,
)
from herandhim.init import init

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _msg_resp(content: str = ""):
    return MagicMock(
        choices=[
            MagicMock(
                message=MagicMock(
                    content=content,
                    tool_calls=None,
                    model_dump=lambda: {"role": "assistant", "content": content},
                )
            )
        ]
    )


class _StreamProvider(LLMProvider):
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks

    def chat(self, messages, tools=None, tool_choice="auto", **kwargs):
        sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        if "unified post-turn analysis sidecar" in sys_txt:
            return _msg_resp("{}")
        return _msg_resp("".join(self._chunks))

    def chat_stream(self, messages, tools=None, tool_choice="auto", **kwargs):
        full = ""
        for ch in self._chunks:
            full += ch
            yield {"type": "text_delta", "text": ch}
        yield {"type": "done"}
        return _msg_resp(full)


@pytest.fixture
def isolated_thai_home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERANDHIM_HOME", str(home))
    config.reset()
    (home / "herandhim.json").write_text(
        json.dumps(
            {
                "agent": {"language": "th"},
                "companion": {"userLanguage": "th", "companionName": "โคมิ"},
                "relationship": {"startMode": "getting_close", "pacing": "balanced"},
                "persona": {"timezone": "Asia/Bangkok"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    config.load(force=True)
    yield home
    config.reset()


# ── 1. Pure Thai Soul Template & Loading ──────────────────────────────────────


def test_thai_soul_template_has_no_cjk_and_no_health_nagging():
    soul_text = load_thai_soul_template()
    assert soul_text.strip(), "SOUL.th.md must exist and be non-empty"
    assert not _CJK_RE.search(soul_text), "SOUL.th.md must contain zero CJK characters"
    assert "คอยถามไถ่เรื่องกินข้าว การพักผ่อน และสุขภาพใจอยู่เรื่อยๆ" not in soul_text
    assert "สไตล์การพิมพ์แชท" in soul_text


def test_onboard_thai_soul_has_no_cjk_and_no_health_nagging(tmp_path: Path):
    for archetype in ("healer", "playful", "witty", "power"):
        sub = tmp_path / archetype
        choices = {
            "userLanguage": "th",
            "userName": "เปเปอร์",
            "companionName": "โคมิ",
            "companionGender": "female",
            "archetype": archetype,
            "tone": "sweet",
            "relationshipStartMode": "getting_close",
        }
        onboard._generate_soul_file(choices, str(sub))
        soul = (sub / "soul" / "SOUL.md").read_text(encoding="utf-8")
        assert not _CJK_RE.search(soul), f"Thai SOUL.md ({archetype}) must have no CJK"
        assert "คอยถามไถ่เรื่องกินข้าว การพักผ่อน และสุขภาพใจอยู่เรื่อยๆ" not in soul


def test_init_copies_thai_soul_when_language_is_th(isolated_thai_home: Path):
    init(str(isolated_thai_home))
    soul_file = isolated_thai_home / "context" / "soul" / "SOUL.md"
    assert soul_file.is_file()
    content = soul_file.read_text(encoding="utf-8")
    assert not _CJK_RE.search(content)
    assert "สไตล์การพิมพ์แชท" in content
    assert not (isolated_thai_home / "context" / "soul" / "SOUL.th.md").exists()


def test_agent_replaces_legacy_chinese_soul_in_thai_mode(isolated_thai_home: Path):
    ctx = isolated_thai_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills", "knowledge", "calendar", "tools"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)

    # Copy the legacy Chinese templates/soul/SOUL.md to simulate an old install
    legacy_soul = (
        Path(__file__).resolve().parent.parent
        / "herandhim"
        / "templates"
        / "soul"
        / "SOUL.md"
    ).read_text(encoding="utf-8")
    assert is_legacy_chinese_soul(legacy_soul)
    (ctx / "soul" / "SOUL.md").write_text(legacy_soul, encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("เธอเป็นแฟนสาวชาวไทยที่เป็นกันเอง", encoding="utf-8")

    agent = Agent(
        provider=_StreamProvider(["โอเคเลย"]),
        session_id="test:legacy-soul",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )

    assert not _CJK_RE.search(agent.soul_instruction)
    assert "สไตล์การพิมพ์แชท" in agent.soul_instruction
    assert not _CJK_RE.search(agent.messages[0]["content"])
    # Repaired on disk inside HERANDHIM_HOME too
    repaired = (ctx / "soul" / "SOUL.md").read_text(encoding="utf-8")
    assert not _CJK_RE.search(repaired)


def test_agent_fallback_to_thai_soul_when_soul_dir_empty(isolated_thai_home: Path):
    ctx = isolated_thai_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    (ctx / "persona" / "persona.md").write_text("คุยสบายๆ เหมือนเพื่อนสนิท", encoding="utf-8")

    agent = Agent(
        provider=_StreamProvider(["จ้า"]),
        session_id="test:empty-soul",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )

    assert "สไตล์การพิมพ์แชท" in agent.soul_instruction
    assert not _CJK_RE.search(agent.messages[0]["content"])


def test_agent_keeps_valid_thai_soul_with_short_kanji_name(isolated_thai_home: Path):
    ctx = isolated_thai_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    custom_thai_soul = (
        "# Komorebi — Soul\n\n"
        "เธอคือ 井上 詩織 (Inoue Shiori) — แฟนสาวขี้เล่นและจริงใจ\n"
        "ชอบคุยสั้นๆ สบายๆ ไม่จ้ำจี้จ้ำไช\n"
    )
    assert not is_legacy_chinese_soul(custom_thai_soul)
    (ctx / "soul" / "SOUL.md").write_text(custom_thai_soul, encoding="utf-8")

    agent = Agent(
        provider=_StreamProvider(["จ้า"]),
        session_id="test:custom-kanji-name",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )
    assert "Inoue Shiori" in agent.soul_instruction


# ── 2. Tag, CJK, and English-Word Leak Cleanup ────────────────────────────────


def test_clean_thai_ai_slop_strips_real_log_xml_html_tags():
    assert clean_thai_ai_slop("</final>\n</div>") == ""
    assert clean_thai_ai_slop("ได้สิ เดี๋ยวจัดให้</final>\n</div>") == "ได้สิ เดี๋ยวจัดให้"
    assert clean_thai_ai_slop("<final>โอเคเลยนะ</final>") == "โอเคเลยนะ"
    assert clean_thai_ai_slop("<think>\nผู้ใช้เหนื่อย ต้องปลอบ\n</think>\nกอดๆ นะ") == "กอดๆ นะ"
    assert clean_thai_ai_slop("<div>ฟองแรก</div><div>ฟองสอง</div>") == "ฟองแรก\n\nฟองสอง"
    assert strip_leaked_markup("ส่งลิงก์ <https://example.com> กับ <3 นะ") == "ส่งลิงก์ <https://example.com> กับ <3 นะ"


def test_clean_thai_ai_slop_strips_leaked_cjk_unless_user_requests_cjk():
    log_sample = "พอเราจะทำงาน它也มาเกาะขาไม่ยอมไปไหนเลย"
    assert clean_thai_ai_slop(log_sample) == "พอเราจะทำงานมาเกาะขาไม่ยอมไปไหนเลย"
    assert clean_thai_ai_slop("วันนี้เหนื่อยมาก（累死了）") == "วันนี้เหนื่อยมาก"
    assert clean_thai_ai_slop("วันนี้เหนื่อยมาก，真的") == "วันนี้เหนื่อยมาก"

    # Talking about Japan in general must STILL strip accidental Chinese leaks
    assert not should_preserve_cjk("วันนี้อากาศที่ญี่ปุ่นหนาวไหม")
    assert clean_thai_ai_slop(
        log_sample,
        user_text="วันนี้อากาศที่ญี่ปุ่นหนาวไหม",
    ) == "พอเราจะทำงานมาเกาะขาไม่ยอมไปไหนเลย"

    # User message contains CJK or asks for translation/JP-CN name -> preserve CJK
    assert should_preserve_cjk("คำว่า 它也 แปลว่าอะไร")
    assert clean_thai_ai_slop(log_sample, user_text="คำว่า 它也 แปลว่าอะไร") == log_sample
    assert clean_thai_ai_slop(
        "ภาษาญี่ปุ่นเขียนว่า 詩織 นะ",
        user_text="ชื่อภาษาญี่ปุ่นเขียนยังไง",
    ) == "ภาษาญี่ปุ่นเขียนว่า 詩織 นะ"


def test_clean_thai_ai_slop_replaces_isolated_english_leaks_safely():
    assert clean_thai_ai_slop("วันนี้ทำอะไรอยู่Roomบ้างอ่ะ") == "วันนี้ทำอะไรอยู่ห้องบ้างอ่ะ"
    assert clean_thai_ai_slop("วันนี้ทำอะไรอยู่ Room บ้างอ่ะ") == "วันนี้ทำอะไรอยู่ห้องบ้างอ่ะ"
    assert clean_thai_ai_slop("กลับHomeแล้วนะ ชอบฟัง music มาก") == "กลับบ้านแล้วนะ ชอบฟังเพลงมาก"

    # Must NOT touch multi-word English phrases, identifiers, URLs, or code spans
    assert clean_thai_ai_slop("ไป escape room กันมั้ย") == "ไป escape room กันมั้ย"
    assert clean_thai_ai_slop("อยู่ Room 101 นะ") == "อยู่ Room 101 นะ"
    assert clean_thai_ai_slop("ส่งรูปใน LINE แล้ว https://example.com/room") == "ส่งรูปใน LINE แล้ว https://example.com/room"
    assert clean_thai_ai_slop("โค้ด `อยู่Roomบ้าง` ไม่ต้องแก้") == "โค้ด `อยู่Roomบ้าง` ไม่ต้องแก้"


# ── 3. Streaming Sanitizer & LineBot Parity ───────────────────────────────────


def test_thai_stream_sanitizer_cleans_chunks_and_matches_final():
    emitted: list[str] = []
    sanitizer = _ThaiStreamSanitizer(emitted.append, user_text="วันนี้ทำอะไรอยู่")
    chunks = [
        "<think>\nกำลังคิดคำตอบ\n",
        "ไม่ควรหลุดออกไป\n</think>\n",
        "วันนี้ทำอะไร",
        "อยู่Roomบ้างอ่ะ\n\n",
        "พอเราจะทำงาน",
        "它也มาเกาะขา",
        "ไม่ยอมไปไหนเลย</fi",
        "nal>\n</div>",
    ]
    for c in chunks:
        sanitizer.feed(c)
    sanitizer.flush()

    joined = "".join(emitted)
    expected = clean_thai_ai_slop("".join(chunks), user_text="วันนี้ทำอะไรอยู่")
    assert joined == expected
    assert joined == "วันนี้ทำอะไรอยู่ห้องบ้างอ่ะ\n\nพอเราจะทำงานมาเกาะขาไม่ยอมไปไหนเลย"


def test_agent_chat_stream_end_to_end_sanitizes_log_leaks(isolated_thai_home: Path):
    ctx = isolated_thai_home / "context"
    for sub in ("soul", "persona", "profile", "memory", "skills"):
        (ctx / sub).mkdir(parents=True, exist_ok=True)
    (ctx / "soul" / "SOUL.md").write_text(load_thai_soul_template(), encoding="utf-8")
    (ctx / "persona" / "persona.md").write_text("แฟนสาวขี้เล่น", encoding="utf-8")

    chunks = [
        "วันนี้ทำอะไรอยู่",
        "Roomบ้างอ่ะ\n",
        "พอเราจะทำงาน它也",
        "มาเกาะขาไม่ยอมไปไหนเลย</final>\n",
        "</div>",
    ]
    agent = Agent(
        provider=_StreamProvider(chunks),
        session_id="test:stream-leaks",
        memory_dir=str(ctx / "memory"),
        skills_dirs=[str(ctx / "skills")],
        soul_path=str(ctx / "soul"),
        persona_path=str(ctx / "persona"),
        profile_path=str(ctx / "profile"),
        auto_compaction=False,
    )

    emitted: list[str] = []
    final_text = agent.chat_stream("ทำไรอยู่", on_token=emitted.append)
    agent._bg_executor.shutdown(wait=True)

    assert "".join(emitted) == final_text
    assert "</final>" not in final_text
    assert "</div>" not in final_text
    assert "它也" not in final_text
    assert "Room" not in final_text
    assert "อยู่ห้องบ้าง" in final_text


def test_thai_stream_sanitizer_empty_when_only_leaked_tags():
    emitted: list[str] = []
    sanitizer = _ThaiStreamSanitizer(emitted.append)
    sanitizer.feed("</final>\n")
    sanitizer.feed("</div>")
    sanitizer.flush()
    assert emitted == []


def test_line_bot_clean_response_strips_tags_cjk_and_english_leaks():
    dirty = "<think>secret</think>วันนี้ทำอะไรอยู่Roomบ้างอ่ะ\nพอเราจะทำงาน它也มาเกาะขา</final>\n</div>"
    cleaned = _clean_response(dirty, user_text="ทำไรอยู่", is_thai=True)
    assert cleaned == "วันนี้ทำอะไรอยู่ห้องบ้างอ่ะ\nพอเราจะทำงานมาเกาะขา"

    # Non-Thai mode strips tags but preserves CJK
    cn_dirty = "<final>今天好累啊</final>\n</div>"
    assert _clean_response(cn_dirty, is_thai=False) == "今天好累啊"


def test_telegram_bot_clean_response_parity_with_line():
    from herandhim.channels.telegram_bot import _clean_response as tg_clean_response

    dirty = "<think>secret</think>วันนี้ทำอะไรอยู่Roomบ้างอ่ะ\nพอเราจะทำงาน它也มาเกาะขา</final>\n</div>"
    assert tg_clean_response(dirty, user_text="ทำไรอยู่", is_thai=True) == (
        "วันนี้ทำอะไรอยู่ห้องบ้างอ่ะ\nพอเราจะทำงานมาเกาะขา"
    )
    assert tg_clean_response("</final>\n</div>", is_thai=True) == ""
    assert tg_clean_response("<final>今天好累啊</final>\n</div>", is_thai=False) == "今天好累啊"
