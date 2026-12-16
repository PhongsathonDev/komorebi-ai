"""
Photo album — local storage, JSON index, age-based cleanup.

Layout under ``~/.herandhim/context/photos/``:

    index.json                  ← chronological metadata index
    2026-05-23_1002_selfie.jpg
    2026-05-23_1604_selfie.jpg
    reference/                  ← user-supplied character reference images
        portrait_01.jpg
        ...
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from ... import config
from .. import timectx
from ..jsonl_utils import atomic_write_json

logger = logging.getLogger(__name__)
_ALBUM_LOCK = threading.RLock()


def _photos_dir() -> str:
    return os.path.join(str(config.HERANDHIM_HOME), "context", "photos")


def _reference_dir() -> str:
    return os.path.join(_photos_dir(), "reference")


class PhotoAlbum:
    """Stores generated photos with metadata, prunes old entries."""

    def __init__(self, root: str | None = None, retention_days: int = 30) -> None:
        self.root = root or _photos_dir()
        self.retention_days = retention_days
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self._ref_dir, exist_ok=True)

    @property
    def _ref_dir(self) -> str:
        return os.path.join(self.root, "reference")

    # ── Index ────────────────────────────────────────────────────────────

    @property
    def _index_path(self) -> str:
        return os.path.join(self.root, "index.json")

    def _load_index(self) -> list[dict[str, Any]]:
        with _ALBUM_LOCK:
            if not os.path.exists(self._index_path):
                return []
            try:
                with open(self._index_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
                return data.get("entries", [])
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("[PhotoAlbum] failed to load index: %s", exc)
                return []

    def _save_index(self, entries: list[dict[str, Any]]) -> None:
        with _ALBUM_LOCK:
            atomic_write_json(self._index_path, entries, trailing_newline=False)

    # ── Reference images ─────────────────────────────────────────────────

    def list_references(self) -> list[str]:
        d = self._ref_dir
        if not os.path.isdir(d):
            return []
        return sorted(
            os.path.join(d, n) for n in os.listdir(d)
            if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        )

    def primary_reference(self) -> str | None:
        refs = self.list_references()
        return refs[0] if refs else None

    # Canonical face reference filename — one per companion, deterministic so
    # the filename is stable across regenerations.
    REFERENCE_NAME = "companion_reference.jpg"

    def set_reference(self, src_path: str) -> str:
        """Promote ``src_path`` to THE canonical face reference (replacing any
        existing one).  Returns the stored path."""
        import shutil
        d = self._ref_dir
        os.makedirs(d, exist_ok=True)
        for old in self.list_references():     # one face only — clear the rest
            try:
                os.remove(old)
            except OSError:
                pass
        dst = os.path.join(d, self.REFERENCE_NAME)
        shutil.copyfile(src_path, dst)
        return dst

    def save_reference_bytes(self, data: bytes) -> str:
        """Write raw image bytes as the canonical reference, so the same
        face anchors every future shot."""
        d = self._ref_dir
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, self.REFERENCE_NAME)
        with open(dst, "wb") as f:
            f.write(data)
        return dst

    def clear_references(self) -> None:
        """Drop all reference images (e.g. appearance changed on re-customize)."""
        for old in self.list_references():
            try:
                os.remove(old)
            except OSError:
                pass

    # ── Save ─────────────────────────────────────────────────────────────

    def add(
        self,
        src_path: str,
        *,
        kind: str,
        prompt: str,
        metadata: dict[str, Any],
        caption: str = "",
        pinned: bool = False,
        owner: str = "companion",
    ) -> str:
        """Move a freshly generated image into the album and index it.

        Returns the new absolute path inside the album.
        """
        if not os.path.isfile(src_path):
            raise FileNotFoundError(src_path)

        now = timectx.now_in_bot_tz().replace(tzinfo=None)
        ext = os.path.splitext(src_path)[1] or ".jpg"
        name = f"{now.strftime('%Y-%m-%d_%H%M%S')}_{kind}{ext}"
        dst = os.path.join(self.root, name)
        if os.path.exists(dst) and os.path.realpath(src_path) != os.path.realpath(dst):
            name = f"{now.strftime('%Y-%m-%d_%H%M%S')}_{uuid.uuid4().hex[:4]}_{kind}{ext}"
            dst = os.path.join(self.root, name)

        if os.path.dirname(os.path.realpath(src_path)) != os.path.realpath(self.root):
            shutil.move(src_path, dst)
        else:
            dst = src_path

        entry = {
            "id": uuid.uuid4().hex[:10],
            "filename": os.path.basename(dst),
            "path": dst,
            "kind": kind,
            "owner": owner,
            "caption": (caption or "").strip()[:240],
            "pinned": bool(pinned),
            "throwback_count": 0,
            "last_throwback_at": "",
            "timestamp": now.isoformat(timespec="seconds"),
            "prompt": prompt,
            **metadata,
        }
        with _ALBUM_LOCK:
            entries = self._load_index()
            entries.append(entry)
            self._save_index(entries)
        return dst

    def add_user_photo_bytes(
        self,
        data: bytes,
        *,
        mime: str = "image/jpeg",
        caption: str = "",
        pinned: bool = False,
        metadata: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> dict[str, Any]:
        """Store a photo the user sent in the shared album with memory caption."""
        now = timestamp or timectx.now_in_bot_tz()
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)
        ext = ".png" if "png" in mime.lower() else (".webp" if "webp" in mime.lower() else ".jpg")
        name = f"{now.strftime('%Y-%m-%d_%H%M%S')}_{uuid.uuid4().hex[:4]}_user{ext}"
        dst = os.path.join(self.root, name)
        with open(dst, "wb") as f:
            f.write(data)
        entry: dict[str, Any] = {
            "id": uuid.uuid4().hex[:10],
            "filename": name,
            "path": dst,
            "kind": "user_photo",
            "owner": "user",
            "caption": (caption or "").strip()[:240],
            "pinned": bool(pinned),
            "throwback_count": 0,
            "last_throwback_at": "",
            "timestamp": now.isoformat(timespec="seconds"),
            "prompt": "",
            **(metadata or {}),
        }
        with _ALBUM_LOCK:
            entries = self._load_index()
            entries.append(entry)
            self._save_index(entries)
        return entry

    def add_user_photo_data_url(
        self,
        data_url: str,
        *,
        caption: str = "",
        pinned: bool = False,
        metadata: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Decode a ``data:image/...;base64,...`` URL from chat and store in album."""
        raw_url = (data_url or "").strip()
        if not raw_url.startswith("data:") or "," not in raw_url:
            return None
        header, b64_payload = raw_url.split(",", 1)
        mime = "image/jpeg"
        if ";" in header:
            mime = header[5:].split(";", 1)[0].strip() or mime
        try:
            raw_bytes = base64.b64decode(b64_payload, validate=False)
        except Exception:
            return None
        if not raw_bytes:
            return None
        return self.add_user_photo_bytes(
            raw_bytes,
            mime=mime,
            caption=caption,
            pinned=pinned,
            metadata=metadata,
            timestamp=timestamp,
        )

    @staticmethod
    def _matches_ref(entry: dict[str, Any], photo_ref: str) -> bool:
        ref = (photo_ref or "").strip()
        if not ref:
            return False
        return (
            entry.get("id") == ref
            or entry.get("filename") == ref
            or entry.get("path") == ref
        )

    def get_entry(self, photo_ref: str) -> dict[str, Any] | None:
        for e in self._load_index():
            if self._matches_ref(e, photo_ref):
                return e
        return None

    def pin(self, photo_ref: str, *, pinned: bool = True, caption: str | None = None) -> bool:
        """Pin (or unpin) a photo so retention cleanup never deletes it."""
        with _ALBUM_LOCK:
            entries = self._load_index()
            changed = False
            for e in entries:
                if self._matches_ref(e, photo_ref):
                    e["pinned"] = bool(pinned)
                    if caption is not None:
                        e["caption"] = str(caption).strip()[:240]
                    changed = True
                    break
            if changed:
                self._save_index(entries)
            return changed

    def unpin(self, photo_ref: str) -> bool:
        return self.pin(photo_ref, pinned=False)

    def list_pinned(self) -> list[dict[str, Any]]:
        return [e for e in self._load_index() if bool(e.get("pinned", False))]

    # ── Query ────────────────────────────────────────────────────────────

    def recent(self, days: int = 7, kind: str | None = None) -> list[dict[str, Any]]:
        cutoff = timectx.now_in_bot_tz().replace(tzinfo=None) - timedelta(days=days)
        out = []
        for e in self._load_index():
            try:
                ts = datetime.fromisoformat(e["timestamp"])
            except (KeyError, ValueError):
                continue
            if ts < cutoff:
                continue
            if kind and e.get("kind") != kind:
                continue
            out.append(e)
        return out

    def latest(self, kind: str | None = None) -> dict[str, Any] | None:
        entries = self._load_index()
        for e in reversed(entries):
            if kind is None or e.get("kind") == kind:
                return e
        return None

    def throwback_candidates(
        self,
        *,
        now: datetime | None = None,
        min_age_days: int = 14,
        cooldown_days: int = 30,
        prefer_pinned: bool = True,
    ) -> list[dict[str, Any]]:
        """Return past album entries suitable for a throwback memory message."""
        cur = now or timectx.now_in_bot_tz()
        if cur.tzinfo is not None:
            cur = cur.replace(tzinfo=None)
        min_age = timedelta(days=max(0, int(min_age_days)))
        cd = timedelta(days=max(1, int(cooldown_days)))

        out: list[dict[str, Any]] = []
        for e in self._load_index():
            path = str(e.get("path") or "")
            if not path or not os.path.isfile(path):
                continue
            try:
                ts = datetime.fromisoformat(str(e.get("timestamp") or ""))
                if ts.tzinfo is not None:
                    ts = ts.replace(tzinfo=None)
            except ValueError:
                continue
            if (cur - ts) < min_age:
                continue
            last_tb = str(e.get("last_throwback_at") or "")
            if last_tb:
                try:
                    tb_dt = datetime.fromisoformat(last_tb)
                    if tb_dt.tzinfo is not None:
                        tb_dt = tb_dt.replace(tzinfo=None)
                    if (cur - tb_dt) < cd:
                        continue
                except ValueError:
                    pass
            out.append(e)

        out.sort(
            key=lambda e: (
                0 if (prefer_pinned and bool(e.get("pinned", False))) else 1,
                int(e.get("throwback_count") or 0),
                str(e.get("timestamp") or ""),
            )
        )
        return out

    def mark_throwback_sent(self, photo_ref: str, now: datetime | None = None) -> bool:
        cur = now or timectx.now_in_bot_tz()
        if cur.tzinfo is not None:
            cur = cur.replace(tzinfo=None)
        with _ALBUM_LOCK:
            entries = self._load_index()
            changed = False
            for e in entries:
                if self._matches_ref(e, photo_ref):
                    e["throwback_count"] = int(e.get("throwback_count") or 0) + 1
                    e["last_throwback_at"] = cur.isoformat(timespec="seconds")
                    changed = True
                    break
            if changed:
                self._save_index(entries)
            return changed

    # ── Cleanup ──────────────────────────────────────────────────────────

    def cleanup(self, now: datetime | None = None, *, dry_run: bool = False) -> int:
        """Delete unpinned photos older than ``retention_days``. Returns count removed."""
        cur = now or timectx.now_in_bot_tz()
        if cur.tzinfo is not None:
            cur = cur.replace(tzinfo=None)
        cutoff = cur - timedelta(days=self.retention_days)
        with _ALBUM_LOCK:
            entries = self._load_index()
            keep: list[dict[str, Any]] = []
            removed = 0
            for e in entries:
                if bool(e.get("pinned", False)):
                    keep.append(e)
                    continue
                try:
                    ts = datetime.fromisoformat(e["timestamp"])
                    if ts.tzinfo is not None:
                        ts = ts.replace(tzinfo=None)
                except (KeyError, ValueError):
                    keep.append(e)
                    continue
                if ts < cutoff:
                    path = e.get("path", "")
                    if path and os.path.isfile(path):
                        if dry_run:
                            removed += 1
                            keep.append(e)
                            continue
                        try:
                            os.remove(path)
                            removed += 1
                        except OSError as exc:
                            logger.warning("[PhotoAlbum] failed to delete %s: %s", path, exc)
                            keep.append(e)
                            continue
                else:
                    keep.append(e)
            if not dry_run:
                self._save_index(keep)
            if removed and not dry_run:
                logger.info("[PhotoAlbum] cleaned up %d photo(s) older than %d days",
                            removed, self.retention_days)
            return removed



