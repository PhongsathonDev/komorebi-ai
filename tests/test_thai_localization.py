"""Verification tests for Phase 1: Full Thai Localization."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch


def _install_missing_third_party_stubs() -> None:
    """Allow pure-Python unit tests to run even when runtime deps aren't installed."""
    missing_roots = {
        root
        for root in ("openai", "anthropic", "google", "apscheduler", "httpx", "bs4", "rank_bm25", "tavily", "telegram")
        if root not in sys.modules and importlib.util.find_spec(root) is None
    }
    stub_modules = [
        "openai",
        "anthropic",
        "google",
        "google.genai",
        "google.genai.types",
        "apscheduler",
        "apscheduler.schedulers",
        "apscheduler.schedulers.asyncio",
        "apscheduler.triggers",
        "apscheduler.triggers.cron",
        "httpx",
        "bs4",
        "rank_bm25",
        "tavily",
        "telegram",
        "telegram.ext",
    ]
    for mod_name in stub_modules:
        root = mod_name.split(".")[0]
        if root in missing_roots and mod_name not in sys.modules:
            mod = types.ModuleType(mod_name)
            mod.__path__ = []  # type: ignore[attr-defined]
            mod.__getattr__ = lambda _attr: MagicMock()  # type: ignore[method-assign]
            sys.modules[mod_name] = mod

    if "openai" in sys.modules and not hasattr(sys.modules["openai"], "OpenAI"):
        sys.modules["openai"].OpenAI = MagicMock()  # type: ignore[attr-defined]
    if "anthropic" in sys.modules and not hasattr(sys.modules["anthropic"], "Anthropic"):
        sys.modules["anthropic"].Anthropic = MagicMock()  # type: ignore[attr-defined]
    if "rank_bm25" in sys.modules and not hasattr(sys.modules["rank_bm25"], "BM25Okapi"):
        sys.modules["rank_bm25"].BM25Okapi = MagicMock()  # type: ignore[attr-defined]


_install_missing_third_party_stubs()


class TestThaiLocalization(unittest.TestCase):
    def test_companion_validate_thai_defaults(self):
        from herandhim import companion

        lang_keys = [opt["key"] for opt in companion.OPTIONS["userLanguage"]]
        self.assertIn("th", lang_keys)

        cleaned = companion.validate(
            {
                "userGender": "male",
                "userAge": "26-35",
                "userCountry": "TH",
                "userLanguage": "th",
                "companionGender": "female",
                "companionAge": "26-35",
                "companionOccupation": "designer",
                "companionCountry": "TH",
                "archetype": "playful",
                "dynamic": "partners",
                "tone": "sweet",
                "proactivity": "attentive",
                "stress": "listen",
                "deepTalk": "everyday",
                "traits": ["affectionate", "witty", "warm"],
            }
        )
        self.assertEqual(cleaned["userLanguage"], "th")
        self.assertEqual(cleaned["userName"], "เธอ")
        self.assertEqual(cleaned["companionName"], "โคมิ")

    def test_thai_soul_and_persona_generation(self):
        from herandhim import onboard

        choices = {
            "userName": "ต้น",
            "userLanguage": "th",
            "userCountry": "TH",
            "companionName": "โคมิ",
            "companionGender": "female",
            "companionCountry": "TH",
            "companionRegion": "Bangkok",
            "companionOccupation": "designer",
            "archetype": "playful",
            "dynamic": "partners",
            "tone": "sweet",
            "stress": "listen",
            "deepTalk": "everyday",
            "traits": ["affectionate", "playful"],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            onboard._generate_soul_file(choices, tmpdir)
            onboard._generate_persona_file(choices, tmpdir)

            soul_path = os.path.join(tmpdir, "soul", "SOUL.md")
            persona_path = os.path.join(tmpdir, "persona", "persona.md")
            self.assertTrue(os.path.isfile(soul_path))
            self.assertTrue(os.path.isfile(persona_path))

            with open(soul_path, "r", encoding="utf-8") as f:
                soul_text = f.read()
            with open(persona_path, "r", encoding="utf-8") as f:
                persona_text = f.read()

            self.assertIn("แฟนสาว", soul_text)
            self.assertIn("โคมิ", soul_text)
            self.assertIn("ภาษาไทย", persona_text)
            self.assertIn("ต้น", persona_text)

    def test_thai_soul_and_persona_respect_just_met_start_mode(self):
        from herandhim import onboard

        choices = {
            "userLanguage": "th",
            "userName": "เปเปอร์",
            "userCountry": "TH",
            "companionName": "ชิโอริ",
            "companionGender": "female",
            "companionCountry": "TH",
            "companionRegion": "Bangkok",
            "companionOccupation": "designer",
            "archetype": "playful",
            "dynamic": "romance",
            "tone": "sweet",
            "stress": "listen",
            "deepTalk": "everyday",
            "traits": ["affectionate", "playful"],
            "relationshipStartMode": "just_met",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            onboard._generate_soul_file(choices, tmpdir)
            onboard._generate_persona_file(choices, tmpdir)

            with open(os.path.join(tmpdir, "soul", "SOUL.md"), "r", encoding="utf-8") as f:
                soul_text = f.read()
            with open(os.path.join(tmpdir, "persona", "persona.md"), "r", encoding="utf-8") as f:
                persona_text = f.read()

            self.assertNotIn("แฟนสาว", soul_text)
            self.assertNotIn("แฟนสาว", persona_text)
            self.assertNotIn("ติดแฟน", persona_text)
            self.assertIn("หญิงสาว", soul_text)
            self.assertIn("หญิงสาว", persona_text)

    def test_lang_and_proactive_thai(self):
        from herandhim.core import lang
        from herandhim.scheduler import proactive

        with patch("herandhim.config.get_str", return_value="th"):
            self.assertTrue(lang.is_thai())
            self.assertFalse(lang.is_chinese())

            now = datetime(2026, 4, 13, 20, 30)
            prompt = proactive._build_prompt(now)
            self.assertIn("เวลา 20:30", prompt)
            self.assertIn("แชท LINE", prompt)

            wish_prompt = proactive._build_wish_prompt("กินชาบูหม่าล่า", now)
            self.assertIn("กินชาบูหม่าล่า", wish_prompt)
            self.assertIn("วันจันทร์", wish_prompt)

    def test_milestones_thai(self):
        from herandhim.core.memory.milestones import MilestoneManager

        with tempfile.TemporaryDirectory() as tmpdir:
            mm = MilestoneManager(affect_dir=tmpdir)
            mm.ensure_first_chat_date(force_date=date.today().isoformat())
            with patch("herandhim.config.get_str", return_value="th"):
                self.assertEqual(mm.get_relationship_age_str(), "เพิ่งเจอกันวันนี้")

            # Simulate 30 days ago
            from datetime import timedelta

            thirty_days_ago = (date.today() - timedelta(days=30)).isoformat()
            mm._data["first_chat_date"] = thirty_days_ago
            with patch("herandhim.config.get_str", return_value="th"):
                special, desc = mm.is_special_day()
                self.assertTrue(special)
                self.assertEqual(desc, "ครบรอบ 1 เดือน")

    def test_humanize_thai_reactions_and_gap(self):
        from herandhim.core import humanize

        with patch("herandhim.core.humanize.random.random", return_value=0.0):
            self.assertIn(humanize.pick_reaction(False, "5555 ตลกมาก"), humanize._REACT_FUNNY)
            self.assertIn(humanize.pick_reaction(False, "คิดถึงนะ"), humanize._REACT_LOVE)
            self.assertIn(humanize.pick_reaction(False, "วันนี้เหนื่อยมากเลย"), humanize._REACT_SAD)
            self.assertIn(humanize.pick_reaction(False, "เย้ ผ่านแล้ว!"), humanize._REACT_WIN)

        with patch("herandhim.config.get_str", return_value="th"):
            self.assertEqual(humanize.humanize_gap(25), "ประมาณ 25 นาที")
            self.assertEqual(humanize.humanize_gap(180), "ประมาณ 3 ชั่วโมง")
            self.assertEqual(humanize.humanize_gap(60 * 48), "ประมาณ 2 วัน")

    def test_thai_holiday_calendar(self):
        from herandhim.core import culture

        cal = culture.get_calendar("TH")
        self.assertIsNotNone(cal)
        self.assertEqual(cal["country_code"], "TH")

        songkran = culture.get_holiday_for_date("TH", date(2026, 4, 13))
        self.assertIsNotNone(songkran)
        self.assertIn("สงกรานต์", songkran["name_local"])

        loy_krathong = culture.get_holiday_for_date("TH", date(2026, 11, 24))
        self.assertIsNotNone(loy_krathong)
        self.assertEqual(loy_krathong["name"], "Loy Krathong")

    def test_thai_safety_crisis_and_notice(self):
        from herandhim.core import safety

        self.assertTrue(safety.detect_crisis("ไม่อยากอยู่แล้ว"))
        self.assertFalse(safety.detect_crisis("วันนี้กินข้าวยัง"))

        msg = safety.crisis_message("TH", "th")
        self.assertIn("1323", msg)
        self.assertIn("02-113-6789", msg)
        self.assertIn("AI", msg)

        notice = safety.first_contact_notice("th")
        self.assertIn("1323", notice)
        self.assertIn("AI", notice)


if __name__ == "__main__":
    unittest.main()
