"""
Routing LLM provider: cheap primary + vision fallback with quota guard.

Wraps two ``LLMProvider`` instances and delegates each request to one of
them based on whether the *current* user turn contains an image. Earlier
image turns are collapsed to concise text placeholders so subsequent text
turns switch right back to the cheap primary model (e.g. DeepSeek) without
burning free vision quota (e.g. Gemini) for the rest of the conversation.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from typing import Any

from .base import LLMProvider

logger = logging.getLogger(__name__)


def _message_has_image(msg: dict[str, Any]) -> bool:
    content = msg.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                return True
    return False


def _image_placeholder(part: dict[str, Any]) -> str:
    img = part.get("image_url")
    desc = ""
    if isinstance(img, dict):
        desc = str(img.get("summary") or img.get("alt") or img.get("description") or "").strip()
    if not desc:
        desc = str(part.get("summary") or part.get("alt") or part.get("description") or "").strip()
    if desc:
        return f"[รูปภาพที่ส่งก่อนหน้า: {desc}]"
    return "[รูปภาพที่ส่งก่อนหน้า]"


class RoutingProvider(LLMProvider):
    """Delegate to ``primary`` for text turns, ``vision`` only when current turn has images."""

    # The wrapper exposes vision support; the agent's _normalize_input check
    # passes images through, and we route to the vision-capable provider.
    supports_images = True

    def __init__(self, primary: LLMProvider, vision: LLMProvider) -> None:
        self.primary = primary
        self.vision = vision

    # ── Diagnostics ────────────────────────────────────────────────────────
    @property
    def model_name(self) -> str:
        return (
            f"{getattr(self.primary, 'model_name', '?')} + "
            f"{getattr(self.vision, 'model_name', '?')}(vision)"
        )

    @staticmethod
    def _latest_user_index(messages: list[dict[str, Any]]) -> int | None:
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                return i
        return None

    @classmethod
    def _current_turn_has_image(cls, messages: list[dict[str, Any]]) -> bool:
        idx = cls._latest_user_index(messages)
        if idx is None:
            return False
        return _message_has_image(messages[idx])

    @staticmethod
    def _has_image(messages: list[dict[str, Any]]) -> bool:
        """Backward-compatible helper: checks whether current user turn has an image."""
        return RoutingProvider._current_turn_has_image(messages)

    @classmethod
    def _collapse_historical_images(
        cls,
        messages: list[dict[str, Any]],
        *,
        keep_latest_user_images: bool = False,
    ) -> list[dict[str, Any]]:
        """Replace historical ``image_url`` blocks with text summaries.

        Ensures text-only primary models (DeepSeek) never receive raw image_url
        objects from earlier turns while keeping conversational context intact.
        """
        latest_idx = cls._latest_user_index(messages)
        out: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            if keep_latest_user_images and idx == latest_idx:
                out.append(msg)
                continue
            content = msg.get("content")
            if not isinstance(content, list) or not _message_has_image(msg):
                out.append(msg)
                continue
            text_pieces: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    if part:
                        text_pieces.append(str(part))
                    continue
                ptype = part.get("type")
                if ptype == "image_url":
                    text_pieces.append(_image_placeholder(part))
                elif ptype == "text":
                    txt = str(part.get("text") or "").strip()
                    if txt:
                        text_pieces.append(txt)
            collapsed = dict(msg)
            collapsed["content"] = "\n".join(text_pieces).strip()
            out.append(collapsed)
        return out

    def _prepare_route(
        self, messages: list[dict[str, Any]],
    ) -> tuple[LLMProvider, list[dict[str, Any]]]:
        if self._current_turn_has_image(messages):
            logger.info(
                "[Routing] current turn has image → vision provider (%s)",
                getattr(self.vision, "model_name", "?"),
            )
            routed_msgs = self._collapse_historical_images(
                messages, keep_latest_user_images=True,
            )
            return self.vision, routed_msgs

        routed_msgs = self._collapse_historical_images(
            messages, keep_latest_user_images=False,
        )
        return self.primary, routed_msgs

    def _pick(self, messages: list[dict[str, Any]]) -> LLMProvider:
        provider, _ = self._prepare_route(messages)
        return provider

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        **kwargs: Any,
    ) -> Any:
        provider, routed_messages = self._prepare_route(messages)
        return provider.chat(
            routed_messages, tools=tools, tool_choice=tool_choice, **kwargs,
        )

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        **kwargs: Any,
    ) -> Generator[dict[str, Any], None, Any]:
        provider, routed_messages = self._prepare_route(messages)
        return (yield from provider.chat_stream(
            routed_messages, tools=tools, tool_choice=tool_choice, **kwargs,
        ))
