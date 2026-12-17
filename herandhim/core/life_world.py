"""Persistent Side-Cast and Companion Personal Mini-Arcs (6.2).

Keeps the companion's recurring social world consistent across days:
  - ``context/life/side_cast.json``: close friends, coworker/boss, regular spots, pet
  - ``context/life/mini_arcs.json``: multi-day personal mini-arcs (projects, hobbies,
    small problems) that carry forward into tomorrow's daily plan and allow the
    companion to genuinely ask the user for advice and update them later.

The ``MiniArc`` schema uses ``owner`` + ``status`` (``open`` | ``awaiting_advice``
| ``resolved`` | ``closed``) so Phase 7.2 Narrative Memory Arcs can build cleanly
on the same data model without duplicating storage.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config
from . import timectx
from .jsonl_utils import atomic_write_json
from .life_sim import resolve_companion_occupation

logger = logging.getLogger(__name__)

_MAX_OPEN_COMPANION_ARCS = 3
_VALID_ARC_STATUSES = frozenset({"open", "awaiting_advice", "resolved", "closed"})
_WORLD_LOCK = threading.RLock()
_DEFAULT_COWORKER_NAMES = frozenset({
    "พี่ต้น", "sam", "周哥", "รุ่นพี่เค็น", "ken", "健太前辈",
})


def _configured_country() -> str:
    return (config.get_str("companion", "companionCountry", default="") or "").strip().upper()


def _life_dir(base_dir: str | Path | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    return config.HERANDHIM_HOME / "context" / "life"


def _atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_json(path, payload)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return default


# ── Side-Cast Store ──────────────────────────────────────────────────────────


class SideCastStore:
    """Manages persistent side characters, regular places, and pet in ``side_cast.json``."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self._dir = _life_dir(base_dir)
        self._path = self._dir / "side_cast.json"

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def _default_side_cast(lang: str, occupation: str, country: str) -> dict[str, Any]:
        ll = (lang or "en").lower()
        is_student = (occupation or "").strip().lower() == "student"
        is_jp = (country or "").strip().upper() == "JP"

        if is_student:
            if is_jp:
                if ll.startswith("th"):
                    return {
                        "characters": [
                            {
                                "name": "ยูอิ",
                                "role": "best_friend",
                                "traits": "เพื่อนสนิทที่มหาลัย สายกิน ชอบชวนไปหาของอร่อยและคาเฟ่หลังเลิกคลาส",
                            },
                            {
                                "name": "รุ่นพี่เร็น",
                                "role": "club_senior",
                                "traits": "รุ่นพี่ในชมรมที่มหาลัย ใจดี ชอบแวะมาชวนคุยเรื่องกิจกรรมและช่วยติว",
                            },
                        ],
                        "places": [
                            {
                                "name": "คาเฟ่แถวมหาลัย (Kissa Komorebi)",
                                "kind": "study_cafe",
                                "note": "ร้านกาแฟเงียบๆ ใกล้มหาลัยที่ชอบแวะไปอ่านหนังสือและปั่นรายงาน",
                            },
                            {
                                "name": "ห้องสมุดมหาลัย",
                                "kind": "campus_spot",
                                "note": "มุมประจำเวลาเตรียมสอบหรืออ่านหนังสือช่วงบ่าย",
                            },
                        ],
                        "pet": {},
                    }
                if ll.startswith("zh"):
                    return {
                        "characters": [
                            {
                                "name": "由衣",
                                "role": "best_friend",
                                "traits": "大学闺蜜，下课常约着一起去探店和喝咖啡",
                            },
                            {
                                "name": "莲学长",
                                "role": "club_senior",
                                "traits": "社团里很照顾人的学长，常帮忙划重点和聊社团活动",
                            },
                        ],
                        "places": [
                            {
                                "name": "学校附近的木漏日咖啡馆",
                                "kind": "study_cafe",
                                "note": "常去自习写报告的安静咖啡馆",
                            },
                            {
                                "name": "大学图书馆",
                                "kind": "campus_spot",
                                "note": "准备考试和赶论文时的常驻自习角落",
                            },
                        ],
                        "pet": {},
                    }
                return {
                    "characters": [
                        {
                            "name": "Yui",
                            "role": "best_friend",
                            "traits": "Close uni friend who always knows cozy cafes around campus after class",
                        },
                        {
                            "name": "Ren-senpai",
                            "role": "club_senior",
                            "traits": "Friendly upperclassman from the campus club who helps out with notes and events",
                        },
                    ],
                    "places": [
                        {
                            "name": "Kissa Komorebi (campus cafe)",
                            "kind": "study_cafe",
                            "note": "Quiet study cafe near campus for iced coffee and assignments",
                        },
                        {
                            "name": "University Library",
                            "kind": "campus_spot",
                            "note": "Go-to spot for reading and exam prep",
                        },
                    ],
                    "pet": {},
                }

            if ll.startswith("th"):
                return {
                    "characters": [
                        {
                            "name": "เมย์",
                            "role": "best_friend",
                            "traits": "เพื่อนสนิทสายกิน ชอบชวนไปหาของอร่อยและนั่งเม้าท์หลังเลิกเรียน",
                        },
                        {
                            "name": "พี่ก้อง",
                            "role": "club_senior",
                            "traits": "รุ่นพี่คณะ/ชมรม ใจดี ชอบช่วยติวและคอยชวนทำกิจกรรมมหาลัย",
                        },
                    ],
                    "places": [
                        {
                            "name": "คาเฟ่อ่านหนังสือใกล้มหาลัย",
                            "kind": "study_cafe",
                            "note": "ร้านประจำที่ชอบแวะไปนั่งอ่านหนังสือและทำโปรเจกต์",
                        },
                        {
                            "name": "ห้องสมุดคณะ",
                            "kind": "campus_spot",
                            "note": "ที่นั่งประจำช่วงใกล้สอบหรือเคลียร์รายงาน",
                        },
                    ],
                    "pet": {},
                }
            if ll.startswith("zh"):
                return {
                    "characters": [
                        {
                            "name": "小夏",
                            "role": "best_friend",
                            "traits": "同校闺蜜，下课常约着一起喝奶茶吐槽日常",
                        },
                        {
                            "name": "周学长",
                            "role": "club_senior",
                            "traits": "社团/系里很照顾人的学长，经常帮忙划重点",
                        },
                    ],
                    "places": [
                        {
                            "name": "学校旁边的自习咖啡馆",
                            "kind": "study_cafe",
                            "note": "常点冰美式、适合赶论文和复习的老地方",
                        },
                    ],
                    "pet": {},
                }
            return {
                "characters": [
                    {
                        "name": "Maya",
                        "role": "best_friend",
                        "traits": "Close classmate who always knows the best study cafes near campus",
                    },
                    {
                        "name": "Sam",
                        "role": "club_senior",
                        "traits": "Friendly upperclassman from the campus club who shares study notes",
                    },
                ],
                "places": [
                    {
                        "name": "Campus Study Cafe",
                        "kind": "study_cafe",
                        "note": "Go-to quiet cafe near campus for reading and assignments",
                    },
                ],
                "pet": {},
            }

        if is_jp:
            if ll.startswith("th"):
                return {
                    "characters": [
                        {
                            "name": "ยูอิ",
                            "role": "best_friend",
                            "traits": "เพื่อนสนิทสายกิน ชอบลากไปคาเฟ่ใหม่ๆ ในเมืองและเล่าเรื่องเม้าท์ไวมาก",
                        },
                        {
                            "name": "รุ่นพี่เค็น",
                            "role": "coworker",
                            "traits": "รุ่นพี่ที่ทำงานใจดี แต่ชอบฝากงานด่วนช่วงเย็น",
                        },
                    ],
                    "places": [
                        {
                            "name": "ร้านกาแฟแถวสถานี (Kissa Komorebi)",
                            "kind": "regular_cafe",
                            "note": "ร้านประจำใกล้สถานีที่ชอบแวะซื้ออเมริกาโน่เย็นตอนเช้า",
                        },
                    ],
                    "pet": {},
                }
            if ll.startswith("zh"):
                return {
                    "characters": [
                        {
                            "name": "由衣",
                            "role": "best_friend",
                            "traits": "爱探店的闺蜜，周末常约一起喝咖啡吐槽日常",
                        },
                        {
                            "name": "健太前辈",
                            "role": "coworker",
                            "traits": "平时很照顾人但偶尔临近下班才发急件的前辈",
                        },
                    ],
                    "places": [
                        {
                            "name": "车站旁咖啡馆",
                            "kind": "regular_cafe",
                            "note": "常买冰美式和可颂的老地方",
                        },
                    ],
                    "pet": {},
                }
            return {
                "characters": [
                    {
                        "name": "Yui",
                        "role": "best_friend",
                        "traits": "Close friend who always knows the newest brunch spot in town",
                    },
                    {
                        "name": "Ken",
                        "role": "coworker",
                        "traits": "Friendly senior teammate who somehow remembers urgent edits at 4pm",
                    },
                ],
                "places": [
                    {
                        "name": "Station-side Kissa Cafe",
                        "kind": "regular_cafe",
                        "note": "Go-to cafe by the station for iced americano",
                    },
                ],
                "pet": {},
            }

        if ll.startswith("th"):
            return {
                "characters": [
                    {
                        "name": "เมย์",
                        "role": "best_friend",
                        "traits": "เพื่อนสนิทสายกิน ชอบลากไปคาเฟ่ใหม่ๆ และเล่าเรื่องเม้าท์ไวมาก",
                    },
                    {
                        "name": "พี่ต้น",
                        "role": "coworker",
                        "traits": "รุ่นพี่ที่ทำงานใจดีแต่ชอบโยนไฟล์ด่วนตอนบ่ายสี่โมง",
                    },
                ],
                "places": [
                    {
                        "name": "ร้านกาแฟปากซอย (Baanbrew)",
                        "kind": "regular_cafe",
                        "note": "ร้านประจำที่ชอบแวะซื้ออเมริกาโน่เย็นตอนเช้า",
                    },
                ],
                "pet": {},
            }
        if ll.startswith("zh"):
            return {
                "characters": [
                    {
                        "name": "小夏",
                        "role": "best_friend",
                        "traits": "爱探店的闺蜜，周末常约一起喝咖啡吐槽日常",
                    },
                    {
                        "name": "周哥",
                        "role": "coworker",
                        "traits": "平时很照顾人但偶尔临近下班才发急件的同事",
                    },
                ],
                "places": [
                    {
                        "name": "楼下转角咖啡馆",
                        "kind": "regular_cafe",
                        "note": "常买冰美式和可颂的老地方",
                    },
                ],
                "pet": {},
            }
        return {
            "characters": [
                {
                    "name": "Maya",
                    "role": "best_friend",
                    "traits": "Close friend who always knows the newest brunch spot and texts voice notes",
                },
                {
                    "name": "Sam",
                    "role": "coworker",
                    "traits": "Friendly senior teammate who somehow remembers urgent edits at 4pm",
                },
            ],
            "places": [
                {
                    "name": "Corner Roasters",
                    "kind": "regular_cafe",
                    "note": "Go-to neighborhood coffee shop for iced americano",
                },
            ],
            "pet": {},
        }

    def _auto_heal_if_needed(
        self,
        data: dict[str, Any],
        *,
        lang: str = "th",
        occupation: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Auto-heal legacy coworker side-cast entries when the companion is a student."""
        occ = (occupation if occupation is not None else resolve_companion_occupation()).strip().lower()
        cntry = (country if country is not None else _configured_country()).strip().upper()
        if occ != "student":
            return data

        changed = False
        chars = list(data.get("characters") or [])
        for c in chars:
            if not isinstance(c, dict):
                continue
            role = str(c.get("role") or "").strip().lower()
            name = str(c.get("name") or "").strip()
            if role == "coworker" and name.lower() in _DEFAULT_COWORKER_NAMES:
                c["role"] = "club_senior"
                if name.lower() in ("sam", "ken"):
                    c["traits"] = "Friendly upperclassman from the campus club who shares study notes"
                elif name in ("周哥", "健太前辈"):
                    c["traits"] = "社团/系里很照顾人的学长，经常帮忙划重点"
                else:
                    c["traits"] = "รุ่นพี่คณะ/ชมรม ใจดี ชอบช่วยติวและคอยชวนทำกิจกรรมมหาลัย"
                changed = True

        if cntry == "JP":
            places = list(data.get("places") or [])
            for p in places:
                if not isinstance(p, dict):
                    continue
                if str(p.get("name") or "").strip() == "ร้านกาแฟปากซอย (Baanbrew)":
                    p["name"] = "คาเฟ่แถวมหาลัย (Kissa Komorebi)"
                    p["kind"] = "study_cafe"
                    p["note"] = "ร้านกาแฟเงียบๆ ใกล้มหาลัยที่ชอบแวะไปอ่านหนังสือและปั่นรายงาน"
                    changed = True

        if changed:
            _atomic_write_json(self._path, data)
        return data

    def load(
        self,
        *,
        auto_seed: bool = True,
        lang: str = "th",
        occupation: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        with _WORLD_LOCK:
            data = _read_json(self._path, None)
            if isinstance(data, dict) and (
                data.get("characters") or data.get("places") or data.get("pet")
            ):
                return self._auto_heal_if_needed(
                    data,
                    lang=lang,
                    occupation=occupation,
                    country=country,
                )
        if auto_seed:
            return self.seed_defaults(lang=lang, occupation=occupation, country=country)
        return {"characters": [], "places": [], "pet": {}}

    def save(self, data: dict[str, Any]) -> None:
        with _WORLD_LOCK:
            _atomic_write_json(self._path, data)

    def seed_defaults(
        self,
        lang: str = "th",
        *,
        occupation: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Seed language- and occupation-matched default side-cast only when not yet present."""
        with _WORLD_LOCK:
            existing = _read_json(self._path, None)
            if isinstance(existing, dict) and (
                existing.get("characters") or existing.get("places") or existing.get("pet")
            ):
                return self._auto_heal_if_needed(
                    existing,
                    lang=lang,
                    occupation=occupation,
                    country=country,
                )

            occ = (occupation if occupation is not None else resolve_companion_occupation()).strip().lower()
            cntry = (country if country is not None else _configured_country()).strip().upper()
            seeded = self._default_side_cast(lang=lang, occupation=occ, country=cntry)
            _atomic_write_json(self._path, seeded)
            return seeded

    def upsert_character(self, name: str, role: str, traits: str) -> dict[str, Any]:
        with _WORLD_LOCK:
            data = self.load(auto_seed=False)
            chars = list(data.get("characters") or [])
            clean_name = (name or "").strip()[:60]
            if not clean_name:
                return data
            entry = {
                "name": clean_name,
                "role": (role or "friend").strip()[:40],
                "traits": (traits or "").strip()[:180],
            }
            updated = False
            for i, c in enumerate(chars):
                if str(c.get("name", "")).strip().lower() == clean_name.lower():
                    chars[i] = entry
                    updated = True
                    break
            if not updated:
                chars.append(entry)
            data["characters"] = chars[:8]
            self.save(data)
            return data

    def upsert_place(self, name: str, kind: str, note: str) -> dict[str, Any]:
        with _WORLD_LOCK:
            data = self.load(auto_seed=False)
            places = list(data.get("places") or [])
            clean_name = (name or "").strip()[:80]
            if not clean_name:
                return data
            entry = {
                "name": clean_name,
                "kind": (kind or "regular_spot").strip()[:40],
                "note": (note or "").strip()[:180],
            }
            updated = False
            for i, p in enumerate(places):
                if str(p.get("name", "")).strip().lower() == clean_name.lower():
                    places[i] = entry
                    updated = True
                    break
            if not updated:
                places.append(entry)
            data["places"] = places[:6]
            self.save(data)
            return data

    def format_for_planner(
        self,
        lang: str = "th",
        *,
        occupation: str | None = None,
        country: str | None = None,
    ) -> str:
        data = self.load(auto_seed=True, lang=lang, occupation=occupation, country=country)
        lines: list[str] = []
        for c in (data.get("characters") or [])[:4]:
            lines.append(f"- {c.get('name')} ({c.get('role')}): {c.get('traits')}")
        for p in (data.get("places") or [])[:3]:
            lines.append(f"- {p.get('name')} ({p.get('kind')}): {p.get('note')}")
        pet = data.get("pet") or {}
        if isinstance(pet, dict) and pet.get("name"):
            lines.append(f"- Pet: {pet.get('name')} ({pet.get('kind', '')})")
        return "\n".join(lines)

    def format_for_volatile(
        self,
        lang: str = "th",
        *,
        occupation: str | None = None,
        country: str | None = None,
    ) -> str:
        data = self.load(auto_seed=True, lang=lang, occupation=occupation, country=country)
        char_bits = [
            f"{c.get('name')} ({c.get('role')})"
            for c in (data.get("characters") or [])[:3]
            if c.get("name")
        ]
        place_bits = [
            str(p.get("name"))
            for p in (data.get("places") or [])[:2]
            if p.get("name")
        ]
        if not char_bits and not place_bits:
            return ""
        joined = ", ".join(char_bits + place_bits)
        if (lang or "en").lower().startswith("th"):
            return f"👥 ตัวละคร/สถานที่ประจำตัวเธอ (ใช้ชื่อเดิมเสมอห้ามเปลี่ยน): {joined}"
        return f"👥 Your consistent side-cast & regular spots (never rename): {joined}"


# ── Companion Personal Mini-Arcs ─────────────────────────────────────────────


@dataclass
class MiniArc:
    """Multi-day personal storyline owned by the companion (or shared later in 7.2)."""

    id: str
    title: str
    owner: str = "companion"
    status: str = "open"  # open | awaiting_advice | resolved | closed
    stage_note: str = ""
    day_count: int = 1
    needs_user_advice: bool = False
    user_advice: str = ""
    outcome: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MiniArcStore:
    """Manages multi-day companion storylines in ``mini_arcs.json``."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self._dir = _life_dir(base_dir)
        self._path = self._dir / "mini_arcs.json"

    @property
    def path(self) -> Path:
        return self._path

    def _load_raw(self) -> dict[str, Any]:
        with _WORLD_LOCK:
            data = _read_json(self._path, {})
            if not isinstance(data, dict):
                data = {}
            arcs = data.get("arcs") if isinstance(data.get("arcs"), list) else []
            return {
                "last_progress_date": str(data.get("last_progress_date") or ""),
                "arcs": [a for a in arcs if isinstance(a, dict)],
            }

    def _save_raw(self, data: dict[str, Any]) -> None:
        with _WORLD_LOCK:
            _atomic_write_json(self._path, data)

    @staticmethod
    def _to_arc(raw: dict[str, Any]) -> MiniArc:
        status = str(raw.get("status") or "open")
        if status not in _VALID_ARC_STATUSES:
            status = "open"
        return MiniArc(
            id=str(raw.get("id") or uuid.uuid4().hex[:8]),
            title=str(raw.get("title") or "").strip(),
            owner=str(raw.get("owner") or "companion"),
            status=status,
            stage_note=str(raw.get("stage_note") or "").strip(),
            day_count=max(1, int(raw.get("day_count") or 1)),
            needs_user_advice=bool(raw.get("needs_user_advice", False)),
            user_advice=str(raw.get("user_advice") or "").strip(),
            outcome=str(raw.get("outcome") or "").strip(),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def list_all(self, *, owner: str | None = None) -> list[MiniArc]:
        data = self._load_raw()
        arcs = [self._to_arc(a) for a in data["arcs"]]
        if owner:
            arcs = [a for a in arcs if a.owner == owner]
        return arcs

    def list_open(self, *, owner: str = "companion") -> list[MiniArc]:
        return [
            a for a in self.list_all(owner=owner)
            if a.status in ("open", "awaiting_advice")
        ]

    def create_arc(
        self,
        title: str,
        *,
        owner: str = "companion",
        stage_note: str = "",
        needs_user_advice: bool = False,
        now: datetime | None = None,
    ) -> MiniArc:
        clean_title = (title or "").strip()[:120]
        if not clean_title:
            raise ValueError("title must not be empty")
        cur = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with _WORLD_LOCK:
            data = self._load_raw()
            arcs = [self._to_arc(a) for a in data["arcs"]]

            # Deduplicate open arc with same title
            for a in arcs:
                if a.owner == owner and a.status in ("open", "awaiting_advice") and a.title.lower() == clean_title.lower():
                    return a

            # Cap max open companion arcs at 3 by closing oldest if needed
            open_same = [a for a in arcs if a.owner == owner and a.status in ("open", "awaiting_advice")]
            if len(open_same) >= _MAX_OPEN_COMPANION_ARCS:
                oldest_id = open_same[0].id
                for a in arcs:
                    if a.id == oldest_id:
                        a.status = "closed"
                        a.updated_at = cur
                        break

            arc = MiniArc(
                id=uuid.uuid4().hex[:8],
                title=clean_title,
                owner=owner,
                status="awaiting_advice" if needs_user_advice else "open",
                stage_note=(stage_note or "").strip()[:200],
                day_count=1,
                needs_user_advice=bool(needs_user_advice),
                created_at=cur,
                updated_at=cur,
            )
            arcs.append(arc)
            data["arcs"] = [a.to_dict() for a in arcs[-30:]]
            self._save_raw(data)
            return arc

    def advance_arc(
        self,
        arc_id: str,
        *,
        stage_note: str | None = None,
        needs_user_advice: bool | None = None,
        status: str | None = None,
        now: datetime | None = None,
    ) -> MiniArc | None:
        cur = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with _WORLD_LOCK:
            data = self._load_raw()
            arcs = [self._to_arc(a) for a in data["arcs"]]
            target: MiniArc | None = None
            for a in arcs:
                if a.id == arc_id:
                    if stage_note is not None:
                        a.stage_note = stage_note.strip()[:200]
                    if needs_user_advice is not None:
                        a.needs_user_advice = bool(needs_user_advice)
                        if a.needs_user_advice and a.status == "open":
                            a.status = "awaiting_advice"
                    if status in _VALID_ARC_STATUSES:
                        a.status = status
                    a.updated_at = cur
                    target = a
                    break
            if target is not None:
                data["arcs"] = [a.to_dict() for a in arcs]
                self._save_raw(data)
            return target

    def record_user_advice(
        self,
        arc_id: str,
        advice_text: str,
        *,
        now: datetime | None = None,
    ) -> MiniArc | None:
        cur = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with _WORLD_LOCK:
            data = self._load_raw()
            arcs = [self._to_arc(a) for a in data["arcs"]]
            target: MiniArc | None = None
            for a in arcs:
                if a.id == arc_id:
                    a.user_advice = (advice_text or "").strip()[:200]
                    a.needs_user_advice = False
                    a.status = "open"
                    a.updated_at = cur
                    target = a
                    break
            if target is not None:
                data["arcs"] = [a.to_dict() for a in arcs]
                self._save_raw(data)
            return target

    def resolve_arc(
        self,
        arc_id: str,
        outcome: str,
        *,
        now: datetime | None = None,
    ) -> MiniArc | None:
        cur = (now or timectx.now_in_bot_tz()).isoformat(timespec="seconds")
        with _WORLD_LOCK:
            data = self._load_raw()
            arcs = [self._to_arc(a) for a in data["arcs"]]
            target: MiniArc | None = None
            for a in arcs:
                if a.id == arc_id:
                    a.outcome = (outcome or "").strip()[:200]
                    a.needs_user_advice = False
                    a.status = "resolved"
                    a.updated_at = cur
                    target = a
                    break
            if target is not None:
                data["arcs"] = [a.to_dict() for a in arcs]
                self._save_raw(data)
            return target

    def increment_daily_progress(self, today_iso: str | None = None) -> list[MiniArc]:
        """Advance ``day_count`` once per calendar day for open companion arcs."""
        today = today_iso or timectx.now_in_bot_tz().date().isoformat()
        with _WORLD_LOCK:
            data = self._load_raw()
            if data.get("last_progress_date") == today:
                return [self._to_arc(a) for a in data["arcs"] if a.get("status") in ("open", "awaiting_advice")]

            arcs = [self._to_arc(a) for a in data["arcs"]]
            for a in arcs:
                if a.owner == "companion" and a.status in ("open", "awaiting_advice"):
                    a.day_count += 1
                    if a.day_count >= 2 and not a.user_advice and not a.needs_user_advice:
                        a.needs_user_advice = True
                        a.status = "awaiting_advice"
                    a.updated_at = timectx.now_in_bot_tz().isoformat(timespec="seconds")

            data["last_progress_date"] = today
            data["arcs"] = [a.to_dict() for a in arcs]
            self._save_raw(data)
            return [a for a in arcs if a.status in ("open", "awaiting_advice")]

    def ensure_active_arc(self, lang: str = "th", now: datetime | None = None) -> MiniArc:
        """Ensure the companion always has at least one ongoing multi-day storyline."""
        open_arcs = self.list_open(owner="companion")
        if open_arcs:
            return open_arcs[0]
        ll = (lang or "en").lower()
        if ll.startswith("th"):
            return self.create_arc(
                "ลองหัดทำขนมอบ / โปรเจกต์เล็กๆ ประจำสัปดาห์",
                stage_note="เพิ่งเริ่มวางแผนว่าจะลองทำสูตรแรกดู ยังแอบลังเลอยู่",
                needs_user_advice=True,
                now=now,
            )
        if ll.startswith("zh"):
            return self.create_arc(
                "本周正在打磨的小项目 / 新手烘焙挑战",
                stage_note="刚起了个头，还在纠结具体细节，想听听对方的意见",
                needs_user_advice=True,
                now=now,
            )
        return self.create_arc(
            "Working through a personal mini-project this week",
            stage_note="Just getting started and weighing two ways to approach it",
            needs_user_advice=True,
            now=now,
        )

    def format_for_planner(self, lang: str = "th") -> str:
        open_arcs = self.list_open(owner="companion")
        if not open_arcs:
            open_arcs = [self.ensure_active_arc(lang=lang)]
        lines: list[str] = []
        for a in open_arcs[:3]:
            advice_tag = f" | user_advice: {a.user_advice}" if a.user_advice else ""
            ask_tag = " [wants user's advice]" if a.needs_user_advice else ""
            lines.append(
                f"- Day {a.day_count}: {a.title} — {a.stage_note}{advice_tag}{ask_tag}"
            )
        return "\n".join(lines)

    def format_for_volatile(self, lang: str = "th") -> str:
        """Compact active mini-arc summary (<= 80 tokens) for volatile prompt tail."""
        open_arcs = self.list_open(owner="companion")
        if not open_arcs:
            return ""
        top = open_arcs[0]
        ll = (lang or "en").lower()
        if ll.startswith("th"):
            if top.needs_user_advice:
                return (
                    f"📖 เรื่องต่อเนื่องของเธอ (วันที่ {top.day_count}): {top.title} — {top.stage_note[:80]} "
                    "(ลองขอคำปรึกษาหรือความเห็นจากอีกฝ่ายจริงจังดูนะ)"
                )
            if top.user_advice:
                return (
                    f"📖 เรื่องต่อเนื่องของเธอ (วันที่ {top.day_count}): {top.title} — "
                    f"อีกฝ่ายเคยแนะนำว่า \"{top.user_advice[:60]}\" (เอาไปลองทำต่อแล้วเล่าผลให้ฟังได้)"
                )
            return f"📖 เรื่องต่อเนื่องของเธอ (วันที่ {top.day_count}): {top.title} — {top.stage_note[:80]}"

        if top.needs_user_advice:
            return (
                f"📖 Ongoing personal arc (Day {top.day_count}): {top.title} — {top.stage_note[:80]} "
                "(genuinely ask for their opinion/advice)"
            )
        if top.user_advice:
            return (
                f"📖 Ongoing personal arc (Day {top.day_count}): {top.title} — "
                f"they advised \"{top.user_advice[:60]}\" (follow up on how it went)"
            )
        return f"📖 Ongoing personal arc (Day {top.day_count}): {top.title} — {top.stage_note[:80]}"

    def get_proactive_candidates(self) -> list[dict[str, Any]]:
        """Return candidate payloads for the Unified Proactive Gate (6.3)."""
        cands: list[dict[str, Any]] = []
        for a in self.list_open(owner="companion")[:2]:
            if a.needs_user_advice:
                cands.append({
                    "id": f"mini_arc_advice:{a.id}",
                    "source": "mini_arc",
                    "topic": a.title,
                    "prompt_hint": (
                        f"You're in the middle of '{a.title}' (Day {a.day_count}: {a.stage_note}). "
                        "Reach out and genuinely ask their advice or opinion on what to do next."
                    ),
                    "priority": 62,
                    "urgency": 0.65,
                    "arc_id": a.id,
                })
            elif a.user_advice:
                cands.append({
                    "id": f"mini_arc_update:{a.id}",
                    "source": "mini_arc",
                    "topic": a.title,
                    "prompt_hint": (
                        f"Remember they gave you advice on '{a.title}' (\"{a.user_advice}\")? "
                        "Give them a warm, natural update on how it went after trying it."
                    ),
                    "priority": 60,
                    "urgency": 0.6,
                    "arc_id": a.id,
                })
        return cands


__all__ = [
    "MiniArc",
    "MiniArcStore",
    "SideCastStore",
]
