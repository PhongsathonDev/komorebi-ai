"""
Resilient JSONL utilities for history, timeline, compaction, and affect logs.

Reads skip corrupt or non-object lines with a warning instead of crashing.
Atomic rewrites use a temporary file in the same directory and ``os.replace``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def get_path_lock(path: str | Path) -> threading.RLock:
    """Return a shared reentrant lock keyed by canonical file path."""
    key = os.path.realpath(str(path))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def file_signature(path: str | Path) -> tuple[int, int] | None:
    """Return ``(st_mtime_ns, st_size)`` for *path*, or None if missing."""
    try:
        st = os.stat(str(path))
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def atomic_replace(
    src: str | Path,
    dst: str | Path,
    *,
    retries: int = 5,
    base_delay: float = 0.02,
) -> None:
    """Replace *dst* with *src*, retrying transient Windows PermissionError locks."""
    src_p = str(src)
    dst_p = str(dst)
    for attempt in range(max(1, retries)):
        try:
            os.replace(src_p, dst_p)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(base_delay * (attempt + 1))


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int = 2,
    trailing_newline: bool = True,
) -> bool:
    """Atomically write *payload* as UTF-8 JSON via a same-dir temp file."""
    p = str(path)
    parent = os.path.dirname(p) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".json_", suffix=".tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=indent)
            if trailing_newline:
                f.write("\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        atomic_replace(tmp_path, p)
        tmp_path = None
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("[JSON] Atomic write failed for %s: %s", p, exc)
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False


def read_jsonl(
    path: str | Path,
    *,
    skip_corrupt: bool = True,
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    """Read a UTF-8 JSONL file into a list of dicts.

    Blank lines are ignored. When *skip_corrupt* is True, malformed JSON lines
    and non-dict JSON values are logged as warnings and skipped rather than
    raising. If *max_items* is set, only the most recent *max_items* valid
    entries are returned.
    """
    p = str(path)
    if not os.path.isfile(p):
        return []

    items: list[dict[str, Any]] = []
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for lineno, raw in enumerate(f, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, ValueError) as exc:
                    if skip_corrupt:
                        logger.warning(
                            "[JSONL] Skipping corrupt line %d in %s: %s",
                            lineno, p, exc,
                        )
                        continue
                    raise
                if not isinstance(parsed, dict):
                    if skip_corrupt:
                        logger.warning(
                            "[JSONL] Skipping non-object JSON on line %d in %s",
                            lineno, p,
                        )
                        continue
                    raise ValueError(f"Expected JSON object on line {lineno} in {p}")
                items.append(parsed)
    except OSError as exc:
        logger.warning("[JSONL] Failed to read %s: %s", p, exc)
        return []

    if max_items is not None and max_items > 0 and len(items) > max_items:
        return items[-max_items:]
    return items


def append_jsonl(path: str | Path, item: dict[str, Any]) -> bool:
    """Append one JSON object line to *path*, creating parent dirs if needed."""
    p = str(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        line = json.dumps(item, ensure_ascii=False) + "\n"
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("[JSONL] Failed to append to %s: %s", p, exc)
        return False


def rewrite_jsonl_atomic(path: str | Path, items: Iterable[dict[str, Any]]) -> bool:
    """Atomically rewrite *path* with *items* via a same-directory temp file."""
    p = str(path)
    parent = os.path.dirname(p) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".jsonl_", suffix=".tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for item in items:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        atomic_replace(tmp_path, p)
        tmp_path = None
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("[JSONL] Atomic rewrite failed for %s: %s", p, exc)
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False


def count_jsonl_lines(path: str | Path) -> int:
    """Count non-empty lines in a JSONL file without parsing JSON."""
    p = str(path)
    if not os.path.isfile(p):
        return 0
    try:
        with open(p, "rb") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def inspect_jsonl_health(path: str | Path) -> dict[str, int]:
    """Inspect a JSONL file and return total, valid, and corrupt line counts."""
    p = str(path)
    if not os.path.isfile(p):
        return {"total_lines": 0, "valid_lines": 0, "corrupt_lines": 0}
    total = 0
    valid = 0
    corrupt = 0
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                total += 1
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        valid += 1
                    else:
                        corrupt += 1
                except (json.JSONDecodeError, ValueError):
                    corrupt += 1
    except OSError as exc:
        logger.warning("[JSONL] Health check failed for %s: %s", p, exc)
    return {"total_lines": total, "valid_lines": valid, "corrupt_lines": corrupt}


__all__ = [
    "append_jsonl",
    "atomic_replace",
    "atomic_write_json",
    "count_jsonl_lines",
    "file_signature",
    "get_path_lock",
    "inspect_jsonl_health",
    "read_jsonl",
    "rewrite_jsonl_atomic",
]
