"""
Say-vs-Do Telemetry (3.7) — zero-cost, non-blocking mismatch detector.

Detects when the assistant's reply claims to have performed an action
(saved a date/reminder, set a cron alarm, sent a selfie/photo, saved a wish,
remembered a fact) without calling the corresponding tool during that turn.
Logs a warning and records a best-effort telemetry event in StorageManager.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ActionRule:
    action: str
    expected_tools: frozenset[str]
    pattern: re.Pattern[str]


_ACTION_RULES: tuple[ActionRule, ...] = (
    ActionRule(
        action="save_date",
        expected_tools=frozenset({"remember_date", "remember"}),
        pattern=re.compile(
            r"(?:จดวัน|บันทึกวัน|จำวันสำคัญ|เมมวัน|saved (?:the |that )?date|added .* to (?:my )?calendar)",
            re.IGNORECASE,
        ),
    ),
    ActionRule(
        action="set_reminder",
        expected_tools=frozenset({"cron_add"}),
        pattern=re.compile(
            r"(?:ตั้งเตือน(?:ให้)?(?:แล้ว|เรียบร้อย)|ตั้งนาฬิกาปลุกให้แล้ว|set a reminder|scheduled (?:a |the )?reminder)",
            re.IGNORECASE,
        ),
    ),
    ActionRule(
        action="send_photo",
        expected_tools=frozenset({"take_selfie", "candid_shot", "send_photo", "send_file"}),
        pattern=re.compile(
            r"(?:ส่งรูป(?:ไป)?ให้(?:แล้ว|ดูนะ)|ถ่ายรูปส่งให้แล้ว|เพิ่งถ่ายเมื่อกี้เลย|sent (?:you )?(?:a |the )?(?:selfie|photo|pic)|here(?:'s| is) (?:my |the )?(?:selfie|photo))",
            re.IGNORECASE,
        ),
    ),
    ActionRule(
        action="save_wish",
        expected_tools=frozenset({"wishlist_add", "bucket_add"}),
        pattern=re.compile(
            r"(?:จดเข้าลิสต์(?:ไว้)?แล้ว|ใส่ในลิสต์(?:ของ)?เราแล้ว|added (?:that |it )?to (?:our )?(?:wishlist|bucket list))",
            re.IGNORECASE,
        ),
    ),
    ActionRule(
        action="remember_fact",
        expected_tools=frozenset({"remember", "remember_date", "wishlist_add", "bucket_add"}),
        pattern=re.compile(
            r"(?:จด(?:ไว้|จำไว้)?(?:ในหัว|เรียบร้อย)?แล้ว(?:นะ)?|บันทึก(?:ข้อมูล|ไว้)?ให้แล้ว|I(?:'ve| have) noted that down)",
            re.IGNORECASE,
        ),
    ),
)


def check_say_vs_do(
    reply_text: str,
    tools_called: Iterable[str] | None,
) -> list[dict[str, Any]]:
    """Return a list of say-vs-do mismatches detected for a single turn."""
    text = (reply_text or "").strip()
    if not text:
        return []
    called = {str(t).strip() for t in (tools_called or ()) if str(t).strip()}
    mismatches: list[dict[str, Any]] = []
    for rule in _ACTION_RULES:
        m = rule.pattern.search(text)
        if not m:
            continue
        if called & rule.expected_tools:
            continue
        mismatches.append({
            "action": rule.action,
            "matched_phrase": m.group(0)[:80],
            "expected_tools": sorted(rule.expected_tools),
            "tools_called": sorted(called),
        })
    return mismatches


def record_say_vs_do(
    reply_text: str,
    tools_called: Iterable[str] | None,
    *,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Check and log any say-vs-do mismatches (best-effort, never raises)."""
    mismatches = check_say_vs_do(reply_text, tools_called)
    if not mismatches:
        return []

    for mm in mismatches:
        logger.warning(
            "[SayVsDo] Potential unfulfilled claim action=%s phrase=%r expected=%s called=%s",
            mm["action"],
            mm["matched_phrase"],
            mm["expected_tools"],
            mm["tools_called"],
        )

    try:
        from .storage import StorageManager
        StorageManager.instance().log_event(
            "say_vs_do_mismatch",
            {"mismatches": mismatches, "reply_preview": (reply_text or "")[:160]},
            session_id=session_id,
        )
    except Exception:
        pass

    return mismatches


__all__ = ["check_say_vs_do", "record_say_vs_do"]
