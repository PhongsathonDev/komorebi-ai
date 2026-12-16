"""
Thought-of-You Discovery Engine (Phase 8.4).

Connects long-term preferences in ``MEMORY.md`` and evidence-backed
``topic_affinity`` patterns from ``AttunementStore`` (7.1) to find timely
songs, restaurants, news, or interesting topics the user would appreciate,
then feeds a single candidate into the Unified Proactive Gate (6.3).

Design rules:
  - Excludes disliked/allergy keys so we never surface something they hate.
  - Per-interest cooldown (default 72h) stored in ``context/thought_of_you_state.json``.
  - Optional web search enrichment (Tavily when configured or injected ``search_fn``);
    gracefully degrades to an offline prompt hint when search is unavailable.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable

from .. import config

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_DEFAULT_COOLDOWN_HOURS = 72.0

_INTEREST_KEY_RE = re.compile(
    r"(like|love|prefer|fav|favorite|hobby|music|band|artist|song|food|dish|cafe|coffee|tea|drink|game|anime|movie|series|book|travel|place|pet|cat|dog|sport|team)",
    re.IGNORECASE,
)
_NEGATIVE_KEY_RE = re.compile(
    r"(dislike|hate|allergy|allergic|avoid|never|fear|phobia|annoy|ex_|sleep_issue|stress)",
    re.IGNORECASE,
)
_SYSTEM_KEYS = frozenset({
    "bot_name", "user_name", "user_profile", "user_city", "assistant_personality",
    "assistant_focus_area", "assistant_tone", "assistant_domain", "onboarding_completed",
    "boss_name",
})


def _to_naive_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now()
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _categorize_key(key: str, value: str) -> str:
    txt = f"{key} {value}".lower()
    if any(w in txt for w in ("music", "song", "band", "artist", "spotify", "indie", "pop", "jazz", "เพลง", "นักร้อง", "วง")):
        return "music"
    if any(w in txt for w in ("food", "dish", "ramen", "sushi", "cafe", "coffee", "tea", "matcha", "restaurant", "กิน", "อาหาร", "กาแฟ", "ชา", "ร้าน")):
        return "food"
    if any(w in txt for w in ("movie", "series", "anime", "film", "netflix", "book", "game", "หนัง", "ซีรีส์", "อนิเมะ", "เกม", "หนังสือ")):
        return "media"
    if any(w in txt for w in ("travel", "trip", "city", "beach", "mountain", "japan", "เที่ยว", "ทะเล", "ภูเขา", "คาเฟ่")):
        return "place"
    return "interest"


def extract_user_interests(agent: Any, *, max_items: int = 8) -> list[dict[str, str]]:
    """Collect safe positive user interests from MEMORY.md and AttunementStore."""
    if agent is None or not hasattr(agent, "memory"):
        return []

    items: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    # 1. Attunement forming/known topic_affinity patterns (7.1)
    try:
        att = getattr(agent.memory, "attunement", None)
        if att is not None:
            for pat in att.list_patterns(include_falsified=False):
                if pat.category != "topic_affinity":
                    continue
                if pat.maturity not in ("forming", "known"):
                    continue
                if _NEGATIVE_KEY_RE.search(pat.key) or _NEGATIVE_KEY_RE.search(pat.description):
                    continue
                ik = f"att:{pat.key}"
                if ik in seen_keys:
                    continue
                seen_keys.add(ik)
                items.append({
                    "key": ik,
                    "interest": pat.description.strip()[:120],
                    "category": _categorize_key(pat.key, pat.description),
                    "source": "attunement",
                })
    except Exception:
        pass

    # 2. Curated long-term memory entries
    try:
        all_mem = agent.memory.list_all() or {}
        for k, v in all_mem.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if not ks or not vs or ks in _SYSTEM_KEYS or ks.startswith("their_photo_"):
                continue
            if _NEGATIVE_KEY_RE.search(ks):
                continue
            if not _INTEREST_KEY_RE.search(ks):
                continue
            ik = f"mem:{ks}"
            if ik in seen_keys:
                continue
            seen_keys.add(ik)
            items.append({
                "key": ik,
                "interest": vs[:120],
                "category": _categorize_key(ks, vs),
                "source": "memory",
            })
    except Exception:
        pass

    return items[:max(1, int(max_items))]


def build_search_query(item: dict[str, str], *, is_thai: bool = True) -> str:
    interest = str(item.get("interest") or "").strip()
    cat = str(item.get("category") or "interest")
    if is_thai:
        if cat == "music":
            return f"{interest} เพลงใหม่ หรือ ข่าวล่าสุด"
        if cat == "food":
            return f"ร้าน{interest} แนะนำ หรือ เมนูน่าลอง"
        if cat == "media":
            return f"{interest} อัปเดตล่าสุด น่าสนใจ"
        return f"{interest} น่าสนใจ ล่าสุด"
    if cat == "music":
        return f"{interest} new release or news"
    if cat == "food":
        return f"best {interest} spot recommendation"
    return f"{interest} interesting update news"


def _default_search_fn(query: str) -> str:
    """Use Tavily web_search only when configured; return '' otherwise."""
    if not config.get("tavily", "apiKey", env="TAVILY_API_KEY"):
        return ""
    try:
        from .tools import web_search
        res = web_search(query, max_results=2, time_range="month")
        if not res or res.startswith("Error:") or res.startswith("Web search error:"):
            return ""
        # Keep concise snippet for prompt budget
        return res[:360].strip()
    except Exception:
        return ""


class ThoughtOfYouStore:
    """Persists per-interest cooldowns so we don't repeat the same topic."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return config.HERANDHIM_HOME / "context" / "thought_of_you_state.json"

    def _load_unlocked(self) -> dict[str, Any]:
        p = self.path
        if not p.is_file():
            return {"surfaced": {}}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("surfaced"), dict):
                return raw
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return {"surfaced": {}}

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp_name, p)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass

    def is_on_cooldown(
        self,
        interest_key: str,
        *,
        cooldown_hours: float = _DEFAULT_COOLDOWN_HOURS,
        now: datetime | None = None,
    ) -> bool:
        cur = _to_naive_now(now)
        with _lock:
            data = self._load_unlocked()
            ts = str(data.get("surfaced", {}).get(interest_key) or "")
        if not ts:
            return False
        try:
            prev = datetime.fromisoformat(ts)
            if prev.tzinfo is not None:
                prev = prev.replace(tzinfo=None)
            return (cur - prev) < timedelta(hours=max(1.0, float(cooldown_hours)))
        except ValueError:
            return False

    def mark_surfaced(self, interest_key: str, *, now: datetime | None = None) -> None:
        if not interest_key:
            return
        cur = _to_naive_now(now)
        with _lock:
            data = self._load_unlocked()
            surfaced = data.setdefault("surfaced", {})
            surfaced[interest_key] = cur.isoformat(timespec="seconds")
            self._save_unlocked(data)


def discover_thought_of_you(
    agent: Any,
    *,
    is_thai: bool = True,
    search_fn: Callable[[str], str] | None = None,
    now: datetime | None = None,
    store: ThoughtOfYouStore | None = None,
    cooldown_hours: float = _DEFAULT_COOLDOWN_HOURS,
) -> dict[str, Any] | None:
    """Pick one off-cooldown user interest and build a Thought-of-You candidate."""
    interests = extract_user_interests(agent)
    if not interests:
        return None

    st = store or ThoughtOfYouStore()
    cur = _to_naive_now(now)
    picked = None
    for item in interests:
        if not st.is_on_cooldown(item["key"], cooldown_hours=cooldown_hours, now=cur):
            picked = item
            break
    if picked is None:
        return None

    query = build_search_query(picked, is_thai=is_thai)
    finder = search_fn or _default_search_fn
    finding = ""
    try:
        finding = str(finder(query) or "").strip()
    except Exception:
        finding = ""

    interest_txt = picked["interest"]
    if is_thai:
        if finding:
            prompt_hint = (
                f"เธอเพิ่งไปเจอสิ่งนี้ที่เกี่ยวกับความชอบของแฟน ({interest_txt}):\n"
                f"{finding}\n"
                "ทักไปเล่าแบบธรรมชาติว่า \"เห็นอันนี้แล้วนึกถึงเธอเลย\" สั้นๆ น่ารัก 1-2 ฟอง อย่าก๊อปเป็นรายงานหรือแปะลิงก์ยาวๆ"
            )
        else:
            prompt_hint = (
                f"นึกถึงเรื่องที่แฟนชอบ ({interest_txt}) — ทักไปชวนคุยแบบจู่ๆ ก็นึกถึง "
                "(\"เมื่อกี้เห็น/ได้ยินอะไรบางอย่างแล้วนึกถึงเธอเลย\") สั้นๆ เป็นธรรมชาติ 1-2 ฟอง"
            )
    else:
        if finding:
            prompt_hint = (
                f"You spotted something connected to what they like ({interest_txt}):\n"
                f"{finding}\n"
                "Text them naturally with 'saw this and thought of you' energy in 1-2 short bubbles, never like a search report."
            )
        else:
            prompt_hint = (
                f"Something reminded you of their interest ({interest_txt}) — text a warm, "
                "casual 'thought of you' note in 1-2 short bubbles."
            )

    return {
        "id": f"thought:{picked['key']}",
        "interest_key": picked["key"],
        "interest": interest_txt,
        "category": picked["category"],
        "source": picked["source"],
        "query": query,
        "finding": finding,
        "prompt_hint": prompt_hint,
    }


__all__ = [
    "ThoughtOfYouStore",
    "build_search_query",
    "discover_thought_of_you",
    "extract_user_interests",
]
