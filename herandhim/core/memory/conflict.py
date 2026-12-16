"""
Healthy Conflict & Repair Store (5.2).

Models a bounded 3-stage cycle (`Rupture` -> `Tension` -> `Repair`) with strict
anti-toxicity guardrails:
  - Blocked when `stage == "just_met"` (strangers don't act jealous/pouty).
  - Blocked during `crisis_active` or `user_high_distress` (never pile on someone
    who is already hurting).
  - Intensity capped per sensitivity preset (`gentle` / `realistic` / `sensitive`)
    and non-toxic prompt rules (no swearing, insults, breakup threats, or
    guilt-tripping).
  - Decays automatically over cooldown hours so conflicts never linger forever,
    and rewards sincere repair with `trust` + `understanding` bonuses and a
    stored lesson so identical topics do not loop repeatedly.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from typing import Any

from ..jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

_COOLDOWN_HOURS: dict[str, float] = {
    "gentle": 6.0,
    "realistic": 12.0,
    "sensitive": 16.0,
}

_SENSITIVITY_RULES: dict[str, dict[str, float | int]] = {
    "gentle": {"min_severity": 2, "min_intensity": 0.75, "max_severity": 1, "absence_hours": 96.0},
    "realistic": {"min_severity": 1, "min_intensity": 0.45, "max_severity": 3, "absence_hours": 48.0},
    "sensitive": {"min_severity": 1, "min_intensity": 0.35, "max_severity": 3, "absence_hours": 36.0},
}

MAX_LESSONS = 15


def _norm_sensitivity(sensitivity: str | None) -> str:
    s = (sensitivity or "realistic").strip().lower()
    return s if s in _SENSITIVITY_RULES else "realistic"


class ConflictStore:
    """Thread-safe JSON-backed state machine for healthy conflict and repair."""

    def __init__(self, rel_dir: str | None = None) -> None:
        if rel_dir is None:
            from ... import config as _cfg

            rel_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "relationship")
        self._rel_dir = rel_dir
        os.makedirs(self._rel_dir, exist_ok=True)
        self._path = os.path.join(self._rel_dir, "conflict.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._active: dict[str, Any] = self._empty_active()
        self._lessons: list[dict[str, Any]] = []
        self._load()

    @staticmethod
    def _empty_active() -> dict[str, Any]:
        return {
            "status": "none",  # "none" | "rupture" | "tension" | "repairing"
            "topic": "",
            "reason": "",
            "severity": 0,
            "turns_in_state": 0,
            "repair_progress": 0,
            "created_at": 0.0,
            "updated_at": 0.0,
        }

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("invalid conflict.json")
            raw_active = data.get("active") or {}
            base = self._empty_active()
            status = str(raw_active.get("status", "none")).lower()
            base["status"] = status if status in ("none", "rupture", "tension", "repairing") else "none"
            base["topic"] = str(raw_active.get("topic", "") or "")
            base["reason"] = str(raw_active.get("reason", "") or "")
            base["severity"] = max(0, min(3, int(raw_active.get("severity", 0) or 0)))
            base["turns_in_state"] = max(0, int(raw_active.get("turns_in_state", 0) or 0))
            base["repair_progress"] = max(0, int(raw_active.get("repair_progress", 0) or 0))
            base["created_at"] = float(raw_active.get("created_at", 0.0) or 0.0)
            base["updated_at"] = float(raw_active.get("updated_at", 0.0) or 0.0)
            self._active = base
            raw_lessons = data.get("lessons") or []
            if isinstance(raw_lessons, list):
                self._lessons = [item for item in raw_lessons if isinstance(item, dict)][-MAX_LESSONS:]
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._active = self._empty_active()
            self._lessons = []
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save(self) -> None:
        payload = {
            "active": dict(self._active),
            "lessons": list(self._lessons[-MAX_LESSONS:]),
        }
        atomic_write_json(self._path, payload, trailing_newline=False)
        self._loaded_sig = file_signature(self._path)

    def _cooldown_check_locked(self, sensitivity: str, now: float) -> bool:
        """Auto-cool expired conflict back to 'none'. Returns True if still active."""
        if self._active["status"] == "none":
            return False
        cool_h = _COOLDOWN_HOURS[_norm_sensitivity(sensitivity)]
        updated = float(self._active.get("updated_at") or 0.0)
        if updated > 0.0 and (now - updated) / 3600.0 >= cool_h:
            self._record_lesson_locked(resolution="time_cooldown", ts=now)
            self._active = self._empty_active()
            self._save()
            return False
        return True

    def _record_lesson_locked(self, resolution: str, ts: float) -> None:
        topic = (self._active.get("topic") or "general").strip()
        if not topic:
            return
        self._lessons.append({
            "topic": topic[:64],
            "reason": (self._active.get("reason") or "")[:120],
            "severity": int(self._active.get("severity") or 1),
            "resolution": resolution,
            "ts": round(ts, 3),
            "date": datetime.fromtimestamp(ts).strftime("%Y-%m-%d"),
        })
        if len(self._lessons) > MAX_LESSONS:
            self._lessons = self._lessons[-MAX_LESSONS:]

    def _recent_lesson_on_topic_locked(self, topic: str, now: float) -> bool:
        norm = (topic or "").strip().lower()
        if not norm:
            return False
        for item in reversed(self._lessons):
            if str(item.get("topic", "")).strip().lower() == norm:
                age_hours = (now - float(item.get("ts") or 0.0)) / 3600.0
                if age_hours < 24.0:
                    return True
        return False

    # ── Queries ───────────────────────────────────────────────────────────────

    def is_active(self, *, sensitivity: str = "realistic", now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._sync_from_disk_locked()
            return self._cooldown_check_locked(sensitivity, ts)

    def get_state(self, *, sensitivity: str = "realistic", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._sync_from_disk_locked()
            self._cooldown_check_locked(sensitivity, ts)
            return {
                **self._active,
                "lessons": list(self._lessons),
            }

    # ── Guards & Triggers ─────────────────────────────────────────────────────

    @staticmethod
    def can_trigger_conflict(
        *,
        stage: str,
        sensitivity: str = "realistic",
        severity: int = 1,
        intensity: float = 0.5,
        body_energy: int = 7,
        crisis_active: bool = False,
        user_high_distress: bool = False,
    ) -> bool:
        """Anti-toxic gate governing whether a rupture is allowed to trigger."""
        if crisis_active or user_high_distress:
            return False
        if (stage or "just_met") == "just_met":
            return False

        rule = _SENSITIVITY_RULES[_norm_sensitivity(sensitivity)]
        sev = max(0, int(severity or 0))
        if sev < int(rule["min_severity"]):
            return False

        min_intensity = float(rule["min_intensity"])
        if int(body_energy) <= 3:
            # Slightly thinner skin when tired, bounded conservatively
            min_intensity = max(0.25, min_intensity - 0.10)

        return float(intensity) >= min_intensity

    def trigger_rupture(
        self,
        topic: str,
        reason: str,
        severity: int,
        *,
        stage: str,
        sensitivity: str = "realistic",
        intensity: float = 0.6,
        body_energy: int = 7,
        crisis_active: bool = False,
        user_high_distress: bool = False,
        now: float | None = None,
    ) -> bool:
        """Start a conflict rupture if anti-toxic guardrails and dedup allow."""
        ts = time.time() if now is None else float(now)
        norm_sens = _norm_sensitivity(sensitivity)
        if not self.can_trigger_conflict(
            stage=stage,
            sensitivity=norm_sens,
            severity=severity,
            intensity=intensity,
            body_energy=body_energy,
            crisis_active=crisis_active,
            user_high_distress=user_high_distress,
        ):
            return False

        capped_sev = max(1, min(int(_SENSITIVITY_RULES[norm_sens]["max_severity"]), int(severity or 1)))
        clean_topic = (topic or "hurt_feelings").strip()[:64]
        clean_reason = (reason or "").strip()[:120]

        with self._lock:
            self._sync_from_disk_locked()
            if self._cooldown_check_locked(norm_sens, ts):
                return False
            if self._recent_lesson_on_topic_locked(clean_topic, ts):
                return False
            self._active = {
                "status": "rupture",
                "topic": clean_topic,
                "reason": clean_reason,
                "severity": capped_sev,
                "turns_in_state": 0,
                "repair_progress": 0,
                "created_at": round(ts, 3),
                "updated_at": round(ts, 3),
            }
            self._save()
            return True

    def check_absence_trigger(
        self,
        hours_silent: float,
        *,
        stage: str,
        sensitivity: str = "realistic",
        crisis_active: bool = False,
        user_high_distress: bool = False,
        now: float | None = None,
    ) -> bool:
        """Trigger a mild severity-1 pout after prolonged unannounced silence once close."""
        if stage not in ("dating", "deeply_bonded"):
            return False
        norm_sens = _norm_sensitivity(sensitivity)
        rule = _SENSITIVITY_RULES[norm_sens]
        threshold = float(rule["absence_hours"])
        if float(hours_silent) < threshold:
            return False
        return self.trigger_rupture(
            topic="silence",
            reason=f"gone quiet for {int(round(hours_silent))}h without a heads up",
            severity=int(rule["min_severity"]),
            stage=stage,
            sensitivity=norm_sens,
            intensity=max(0.65, float(rule["min_intensity"])),
            crisis_active=crisis_active,
            user_high_distress=user_high_distress,
            now=now,
        )

    # ── Cycle progression (Rupture -> Tension -> Repair) ──────────────────────

    def advance_turn(
        self,
        *,
        repair_signal: bool = False,
        escalated: bool = False,
        sensitivity: str = "realistic",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Advance the conflict cycle after a turn and return resolution metadata."""
        ts = time.time() if now is None else float(now)
        norm_sens = _norm_sensitivity(sensitivity)
        with self._lock:
            self._sync_from_disk_locked()
            if not self._cooldown_check_locked(norm_sens, ts):
                return {"status": "none", "resolved": False, "trust_bonus": 0.0, "understanding_bonus": 0.0}

            status = self._active["status"]
            sev = int(self._active.get("severity") or 1)
            topic = self._active.get("topic") or ""
            reason = self._active.get("reason") or ""
            self._active["turns_in_state"] = int(self._active.get("turns_in_state") or 0) + 1
            self._active["updated_at"] = round(ts, 3)

            if repair_signal:
                self._active["repair_progress"] = int(self._active.get("repair_progress") or 0) + 1
                required = 1 if sev <= 1 else 2
                if self._active["repair_progress"] >= required or status == "repairing":
                    self._record_lesson_locked(resolution="repaired", ts=ts)
                    self._active = self._empty_active()
                    self._save()
                    bonus = 2.0 + 0.5 * sev
                    return {
                        "status": "resolved",
                        "resolved": True,
                        "trust_bonus": bonus,
                        "understanding_bonus": bonus,
                        "topic": topic,
                        "reason": reason,
                    }
                self._active["status"] = "repairing"
                self._save()
                return {
                    "status": "repairing",
                    "resolved": False,
                    "trust_bonus": 0.0,
                    "understanding_bonus": 0.0,
                    "topic": topic,
                    "reason": reason,
                }

            if escalated:
                max_sev = int(_SENSITIVITY_RULES[norm_sens]["max_severity"])
                self._active["severity"] = min(max_sev, sev + 1)
                self._active["status"] = "tension" if status != "rupture" else "rupture"
                self._save()
                return {"status": self._active["status"], "resolved": False, "trust_bonus": 0.0, "understanding_bonus": 0.0}

            if status == "rupture":
                self._active["status"] = "tension"
                self._save()
            elif status == "tension" and self._active["turns_in_state"] >= 6 and sev <= 1:
                self._record_lesson_locked(resolution="soft_fade", ts=ts)
                self._active = self._empty_active()
                self._save()
            else:
                self._save()

            return {
                "status": self._active["status"],
                "resolved": False,
                "trust_bonus": 0.0,
                "understanding_bonus": 0.0,
            }

    # ── Volatile Prompt Directive ─────────────────────────────────────────────

    def build_conflict_directive(
        self,
        *,
        is_thai: bool = False,
        sensitivity: str = "realistic",
        now: float | None = None,
    ) -> str:
        """Render a grounded, non-toxic conflict directive when active, else ''."""
        state = self.get_state(sensitivity=sensitivity, now=now)
        status = state["status"]
        if status == "none":
            return ""

        topic = state.get("topic") or "recent tension"
        reason = state.get("reason") or topic
        sev = int(state.get("severity") or 1)

        if is_thai:
            if status == "repairing":
                return (
                    f"🩹 สถานะความสัมพันธ์ตอนนี้: กำลังใจอ่อนและรับฟังคำขอโทษเรื่อง «{reason}» "
                    "— ยังมีความรู้สึกค้างอยู่นิดหน่อย แต่เห็นความตั้งใจง้อแล้ว ค่อยๆ เปิดใจคุยกันดีๆ "
                    "ห้ามด่า ห้ามขู่เลิก และห้ามปั่นความรู้สึกผิด (no guilt-tripping)"
                )
            tone = "งอน/น้อยใจเบาๆ พูดสั้นลงนิดหน่อย" if sev == 1 else "เสียความรู้สึกจริงจัง น้ำเสียงนิ่งและสั้นลง"
            return (
                f"🌧 สถานะความสัมพันธ์ตอนนี้ ({status}, ระดับ {sev}/3): ยังมีเรื่องค้างคาใจเรื่อง «{reason}» "
                f"— แสดงออกอย่างซื่อสัตย์แบบคนรักที่มีวุฒิภาวะ ({tone}) "
                "กฎเหล็ก: ห้ามด่าหยาบ ห้ามขู่เลิก ห้ามประชดแรงหรือปั่นความรู้สึกผิด (guilt-trip) "
                "และถ้าอีกฝ่ายขอโทษหรืออธิบายดีๆ ให้ค่อยๆ รับฟังและคืนดีกัน"
            )

        if status == "repairing":
            return (
                f"🩹 Relationship Repair: You were hurt about \"{reason}\" and you see them genuinely "
                "trying to make it right. Soften naturally, acknowledge their effort honestly without snapping back, "
                "and NEVER insult, threaten breakup, or guilt-trip."
            )
        tone = "mildly pouty and slightly briefer than usual" if sev == 1 else "quietly hurt and more reserved"
        return (
            f"🌧 Active Tension ({status}, severity {sev}/3) over \"{reason}\": express honest, "
            f"grounded feelings ({tone}). Hard cap: NO insults, NO swearing, NO breakup threats, "
            "NO guilt-tripping. Soften and meet them halfway as soon as they genuinely apologize or talk it through."
        )


__all__ = ["ConflictStore"]
