"""Verify the cheap-primary + vision-fallback RoutingProvider with quota guard."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from herandhim.core.llm.routing import RoutingProvider


def _make_provider(name: str) -> MagicMock:
    p = MagicMock()
    p.model_name = name
    return p


def _text_msgs() -> list[dict]:
    return [
        {"role": "system", "content": "you are kind"},
        {"role": "user", "content": "hello"},
    ]


def _image_msgs(summary: str = "") -> list[dict]:
    img_part: dict = {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}}
    if summary:
        img_part["image_url"]["summary"] = summary
    return [
        {"role": "system", "content": "you are kind"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this?"},
                img_part,
            ],
        },
    ]


class TestRoutingProvider(unittest.TestCase):
    def test_text_only_goes_to_primary(self):
        primary = _make_provider("deepseek-v4-flash")
        vision = _make_provider("gemini-2.5-flash")
        rp = RoutingProvider(primary, vision)

        rp.chat(_text_msgs())

        primary.chat.assert_called_once()
        vision.chat.assert_not_called()

    def test_image_goes_to_vision(self):
        primary = _make_provider("deepseek-v4-flash")
        vision = _make_provider("gemini-2.5-flash")
        rp = RoutingProvider(primary, vision)

        rp.chat(_image_msgs())

        vision.chat.assert_called_once()
        primary.chat.assert_not_called()

    def test_text_turn_after_image_switches_back_to_primary_and_collapses_image(self):
        """After an image turn, follow-up text turns must route back to primary
        with historical images collapsed to text placeholders (quota guard)."""
        primary = _make_provider("deepseek-v4-flash")
        vision = _make_provider("gemini-2.5-flash")
        rp = RoutingProvider(primary, vision)

        msgs = _image_msgs(summary="a sleeping orange cat") + [
            {"role": "assistant", "content": "I see a cat."},
            {"role": "user", "content": "what color was it?"},
        ]
        rp.chat(msgs)

        primary.chat.assert_called_once()
        vision.chat.assert_not_called()
        sent_msgs = primary.chat.call_args[0][0]
        hist_user = sent_msgs[1]
        self.assertIsInstance(hist_user["content"], str)
        self.assertIn("[รูปภาพที่ส่งก่อนหน้า: a sleeping orange cat]", hist_user["content"])
        self.assertIn("what is this?", hist_user["content"])

    def test_new_image_turn_keeps_current_image_and_collapses_older_images(self):
        primary = _make_provider("deepseek-v4-flash")
        vision = _make_provider("gemini-2.5-flash")
        rp = RoutingProvider(primary, vision)

        msgs = _image_msgs() + [
            {"role": "assistant", "content": "cute cat!"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "and this one?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,yy"}},
                ],
            },
        ]
        rp.chat(msgs)

        vision.chat.assert_called_once()
        primary.chat.assert_not_called()
        sent_msgs = vision.chat.call_args[0][0]
        self.assertIsInstance(sent_msgs[1]["content"], str)
        self.assertIn("[รูปภาพที่ส่งก่อนหน้า]", sent_msgs[1]["content"])
        self.assertIsInstance(sent_msgs[-1]["content"], list)

    def test_supports_images_true(self):
        rp = RoutingProvider(_make_provider("a"), _make_provider("b"))
        self.assertTrue(rp.supports_images)

    def test_chat_stream_delegates_and_switches_back(self):
        primary = _make_provider("primary")
        vision = _make_provider("vision")

        def stream_text(*args, **kwargs):
            yield {"type": "text_delta", "text": "hi from primary"}

        def stream_vision(*args, **kwargs):
            yield {"type": "text_delta", "text": "i see a cat"}

        primary.chat_stream.side_effect = stream_text
        vision.chat_stream.side_effect = stream_vision

        rp = RoutingProvider(primary, vision)

        self.assertEqual(list(rp.chat_stream(_text_msgs())), [{"type": "text_delta", "text": "hi from primary"}])
        self.assertEqual(list(rp.chat_stream(_image_msgs())), [{"type": "text_delta", "text": "i see a cat"}])

        follow_up = _image_msgs() + [
            {"role": "assistant", "content": "I see a cat."},
            {"role": "user", "content": "nice"},
        ]
        self.assertEqual(list(rp.chat_stream(follow_up)), [{"type": "text_delta", "text": "hi from primary"}])

    def test_chat_stream_propagates_return_value(self):
        primary = _make_provider("primary")
        vision = _make_provider("vision")
        sentinel = object()

        def stream_with_return(*args, **kwargs):
            yield {"type": "text_delta", "text": "chunk"}
            return sentinel

        primary.chat_stream.side_effect = stream_with_return
        rp = RoutingProvider(primary, vision)
        gen = rp.chat_stream(_text_msgs())

        chunks = []
        captured_return = None
        while True:
            try:
                chunks.append(next(gen))
            except StopIteration as si:
                captured_return = si.value
                break

        self.assertEqual(chunks, [{"type": "text_delta", "text": "chunk"}])
        self.assertIs(captured_return, sentinel)

    def test_kwargs_pass_through(self):
        primary = _make_provider("p")
        vision = _make_provider("v")
        rp = RoutingProvider(primary, vision)

        rp.chat(_text_msgs(), tools=[{"name": "t"}], temperature=0.4)

        _, kwargs = primary.chat.call_args
        self.assertEqual(kwargs.get("tools"), [{"name": "t"}])
        self.assertEqual(kwargs.get("temperature"), 0.4)
