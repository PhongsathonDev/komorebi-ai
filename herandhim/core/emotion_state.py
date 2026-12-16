"""
Continuous Companion Emotion State (5.1).

Tracks the companion's persistent multi-emotion vector across turns with
per-emotion exponential half-life decay toward baselines and a bounded
residue queue so feelings linger naturally and fade over real time.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime
from typing import Any

from .jsonl_utils import atomic_write_json, file_signature, get_path_lock

logger = logging.getLogger(__name__)

EMOTION_HALF_LIVES_HOURS: dict[str, float] = {
    "warmth": 12.0,
    "happy": 6.0,
    "playful": 4.0,
    "shy": 2.0,
    "lonely": 18.0,
    "sad": 8.0,
    "hurt": 10.0,
    "annoyed": 4.5,
    "anxious": 5.0,
}

EMOTION_BASELINES: dict[str, float] = {
    "warmth": 0.35,
    **{k: 0.0 for k in EMOTION_HALF_LIVES_HOURS if k != "warmth"},
}

MAX_RESIDUE_ITEMS = 12


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


class EmotionalState:
    """Persistent companion emotional vector with exponential half-life decay."""

    def __init__(self, affect_dir: str | None = None) -> None:
        if affect_dir is None:
            from .. import config as _cfg

            affect_dir = os.path.join(str(_cfg.HERANDHIM_HOME), "context", "affect")
        self._affect_dir = affect_dir
        os.makedirs(self._affect_dir, exist_ok=True)
        self._path = os.path.join(self._affect_dir, "emotion_state.json")
        self._lock = get_path_lock(self._path)
        self._loaded_sig: tuple[int, int] | None = None
        self._values: dict[str, float] = dict(EMOTION_BASELINES)
        self._updated_at: float = time.time()
        self._residue: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not os.path.isfile(self._path):
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("invalid emotion_state.json")
            raw_vals = data.get("values") or {}
            self._values = {
                k: _clamp01(float(raw_vals.get(k, EMOTION_BASELINES[k])))
                for k in EMOTION_HALF_LIVES_HOURS
            }
            self._updated_at = float(data.get("updated_at") or time.time())
            raw_res = data.get("residue") or []
            if isinstance(raw_res, list):
                self._residue = [r for r in raw_res if isinstance(r, dict)][-MAX_RESIDUE_ITEMS:]
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            self._values = dict(EMOTION_BASELINES)
            self._updated_at = time.time()
            self._residue = []
        self._loaded_sig = file_signature(self._path)

    def _sync_from_disk_locked(self) -> None:
        if file_signature(self._path) != self._loaded_sig:
            self._load()

    def _save(self) -> None:
        payload = {
            "values": {k: round(v, 4) for k, v in self._values.items()},
            "updated_at": round(self._updated_at, 3),
            "residue": list(self._residue[-MAX_RESIDUE_ITEMS:]),
        }
        atomic_write_json(self._path, payload, trailing_newline=False)
        self._loaded_sig = file_signature(self._path)

    def _decay_locked(self, now: float | None = None) -> float:
        self._sync_from_disk_locked()
        ts = time.time() if now is None else float(now)
        elapsed_hours = max(0.0, (ts - self._updated_at) / 3600.0)
        if elapsed_hours > 0.0:
            for emo, half_life in EMOTION_HALF_LIVES_HOURS.items():
                baseline = EMOTION_BASELINES[emo]
                cur = self._values.get(emo, baseline)
                factor = math.pow(0.5, elapsed_hours / max(0.25, half_life))
                self._values[emo] = _clamp01(baseline + (cur - baseline) * factor)
            self._updated_at = ts
        elif ts < self._updated_at:
            self._updated_at = ts
        return elapsed_hours

    def _push_residue_locked(self, emotion: str, delta: float, reason: str, source: str, ts: float) -> None:
        if emotion not in EMOTION_HALF_LIVES_HOURS or abs(delta) < 1e-4:
            return
        self._residue.append({
            "emotion": emotion,
            "delta": round(float(delta), 3),
            "reason": (reason or "")[:120],
            "source": (source or "chat")[:32],
            "ts": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
        })
        if len(self._residue) > MAX_RESIDUE_ITEMS:
            self._residue = self._residue[-MAX_RESIDUE_ITEMS:]

    def decay(self, now: float | None = None) -> dict[str, float]:
        """Decay all emotions toward baseline using per-emotion half-lives."""
        with self._lock:
            elapsed = self._decay_locked(now)
            if elapsed > 0.0:
                self._save()
            return dict(self._values)

    def apply_stimulus(
        self,
        emotion: str,
        delta: float,
        *,
        reason: str = "",
        source: str = "chat",
        now: float | None = None,
    ) -> dict[str, float]:
        """Decay to *now*, apply *delta* to *emotion* in [0, 1], and append residue."""
        key = (emotion or "").strip().lower()
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._decay_locked(ts)
            if key in EMOTION_HALF_LIVES_HOURS:
                old = self._values.get(key, EMOTION_BASELINES[key])
                self._values[key] = _clamp01(old + float(delta))
                self._push_residue_locked(key, delta, reason, source, ts)
            self._updated_at = ts
            self._save()
            return dict(self._values)

    def apply_silence(
        self,
        hours_silent: float,
        *,
        stage: str = "just_met",
        now: float | None = None,
    ) -> dict[str, float]:
        """Decay existing feelings and build lonely residue after long silence."""
        ts = time.time() if now is None else float(now)
        hrs = max(0.0, float(hours_silent))
        with self._lock:
            self._decay_locked(ts)
            if hrs >= 18.0 and stage != "just_met":
                stage_scale = 1.25 if stage in ("dating", "deeply_bonded") else 0.75
                target = min(0.85, ((hrs - 18.0) / 48.0) * 0.65 * stage_scale)
                cur_lonely = self._values.get("lonely", 0.0)
                new_lonely = max(cur_lonely, target)
                if new_lonely > cur_lonely:
                    self._values["lonely"] = new_lonely
                    if new_lonely - cur_lonely >= 0.05:
                        self._push_residue_locked(
                            "lonely",
                            new_lonely - cur_lonely,
                            f"silent {int(round(hrs))}h",
                            "silence",
                            ts,
                        )
            self._updated_at = ts
            self._save()
            return dict(self._values)

    def apply_turn_signal(
        self,
        sentiment: str,
        intensity: float,
        *,
        distress_target: str = "none",
        conflict_signal: bool = False,
        repair_signal: bool = False,
        companion_emotion: str = "",
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, float]:
        """Translate unified sidecar signals into continuous companion emotion deltas."""
        ts = time.time() if now is None else float(now)
        mag = max(0.1, min(1.0, float(intensity)))
        target = (distress_target or "none").lower()
        sent = (sentiment or "neutral").lower()
        deltas: dict[str, float] = {}

        if repair_signal:
            deltas["hurt"] = -0.35
            deltas["annoyed"] = -0.35
            deltas["warmth"] = deltas.get("warmth", 0.0) + 0.18
            deltas["lonely"] = -0.15

        if conflict_signal or (sent == "negative" and target in ("companion", "relationship")):
            deltas["hurt"] = deltas.get("hurt", 0.0) + 0.28 * mag
            deltas["annoyed"] = deltas.get("annoyed", 0.0) + 0.25 * mag
            deltas["warmth"] = deltas.get("warmth", 0.0) - 0.12 * mag
            deltas["playful"] = deltas.get("playful", 0.0) - 0.15 * mag
        elif sent == "negative" and target == "external":
            # User venting about work/life draws empathy, never companion hurt/annoyed.
            deltas["warmth"] = deltas.get("warmth", 0.0) + 0.18 * mag
            deltas["lonely"] = deltas.get("lonely", 0.0) - 0.20
            deltas["sad"] = deltas.get("sad", 0.0) + 0.08 * mag
        elif sent == "positive":
            deltas["happy"] = deltas.get("happy", 0.0) + 0.22 * mag
            deltas["warmth"] = deltas.get("warmth", 0.0) + 0.16 * mag
            deltas["playful"] = deltas.get("playful", 0.0) + 0.12 * mag
            deltas["lonely"] = deltas.get("lonely", 0.0) - 0.25
            deltas["sad"] = deltas.get("sad", 0.0) - 0.15
        else:
            deltas["lonely"] = deltas.get("lonely", 0.0) - 0.10

        emo_hint = (companion_emotion or "").strip().lower()
        if emo_hint in EMOTION_HALF_LIVES_HOURS:
            # Never override external-venting empathy with hurt/annoyed unless explicit conflict
            if not (sent == "negative" and target == "external" and not conflict_signal and emo_hint in ("hurt", "annoyed")):
                deltas[emo_hint] = deltas.get(emo_hint, 0.0) + 0.15

        with self._lock:
            self._decay_locked(ts)
            for emo, delta in deltas.items():
                if emo not in EMOTION_HALF_LIVES_HOURS:
                    continue
                old = self._values.get(emo, EMOTION_BASELINES[emo])
                new_val = _clamp01(old + delta)
                self._values[emo] = new_val
                if abs(new_val - old) >= 0.03:
                    self._push_residue_locked(emo, new_val - old, reason or emo_hint or sent, "chat", ts)
            self._updated_at = ts
            self._save()
            return dict(self._values)

    def soothe_conflict(self, now: float | None = None) -> dict[str, float]:
        """Soften residual hurt/annoyance when a conflict resolves."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._decay_locked(ts)
            self._values["hurt"] = _clamp01(self._values.get("hurt", 0.0) * 0.25)
            self._values["annoyed"] = _clamp01(self._values.get("annoyed", 0.0) * 0.20)
            self._values["warmth"] = _clamp01(max(self._values.get("warmth", 0.35), 0.50))
            self._updated_at = ts
            self._save()
            return dict(self._values)

    def dominant_emotion(self, now: float | None = None) -> tuple[str, float]:
        """Return the highest emotion exceeding its baseline by >= 0.20, else ('calm', 0.0)."""
        vals = self.decay(now=now)
        best_name = "calm"
        best_val = 0.0
        best_excess = 0.0
        for emo, val in vals.items():
            excess = val - EMOTION_BASELINES.get(emo, 0.0)
            if excess >= 0.20 and excess > best_excess:
                best_excess = excess
                best_name = emo
                best_val = val
        if best_name == "calm":
            return ("calm", 0.0)
        return (best_name, round(best_val, 3))

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return decayed values, dominant emotion, and recent residue."""
        vals = self.decay(now=now)
        dom, dom_val = self.dominant_emotion(now=now)
        with self._lock:
            self._sync_from_disk_locked()
            residue = list(self._residue[-5:])
        return {
            "values": {k: round(v, 3) for k, v in vals.items()},
            "dominant": dom,
            "dominant_intensity": dom_val,
            "residue": residue,
        }


__all__ = [
    "EMOTION_BASELINES",
    "EMOTION_HALF_LIVES_HOURS",
    "EmotionalState",
]
