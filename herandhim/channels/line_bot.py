"""
LINE Messaging API channel for herandhim.

Webhook-based channel: LINE sends signed HTTP POST events to ``POST /webhook/line``
(authenticated via HMAC-SHA256 ``X-Line-Signature``). Outbound replies prefer the
free Reply API (up to 5 message bubbles per turn without consuming push quota)
and fall back to the Push API when the reply token is missing/expired or when
proactive messages / daily selfies are pushed.

Session IDs used by this channel: ``line:{user_id}`` (or group/room ID when sent
from a group/room).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .. import config
from ..core.humanize import (
    DeliveryCadenceTracker,
    balance_line_bubbles,
    ends_with_emoji,
    estimate_typing_seconds,
    humanize_gap,
    is_cold_or_busy_pacing,
    line_loading_seconds,
    maybe_add_typo_correction,
    pick_line_sticker,
    regulate_thai_trailing_emoji,
    reply_delay,
    split_burst,
    sync_last_assistant_message,
    vary_bubble_rhythm,
)
from ..core.thai_style import is_short_or_closing_user_turn

if TYPE_CHECKING:
    from ..session_manager import SessionManager

logger = logging.getLogger(__name__)

LINE_API_BASE = "https://api.line.me/v2/bot"
LINE_DATA_API_BASE = "https://api-data.line.me/v2/bot"
LINE_MAX_TEXT_LEN = 5000
LINE_MAX_MESSAGES_PER_CALL = 5
DEFAULT_IMAGE_DEBOUNCE_SEC = 2.5
DEFAULT_TEXT_DEBOUNCE_SEC = 1.8

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_PROGRESS_LINE_RE = re.compile(r"\n\n.{0,60}[：:]\s*\n\n")
_THAI_CHAR_RE = re.compile(r"[\u0e00-\u0e7f]")


def _should_clean_thai(text: str, is_thai: bool | None) -> bool:
    if is_thai is not None:
        return is_thai
    lang_code = (
        config.get_str("agent", "language", default="")
        or config.get_str("companion", "userLanguage", default="")
    ).strip().lower()
    if lang_code:
        return lang_code.startswith("th")
    return bool(_THAI_CHAR_RE.search(text or ""))


def verify_signature(body: bytes, signature: str | None, channel_secret: str) -> bool:
    """Verify LINE Messaging API ``X-Line-Signature`` header using HMAC-SHA256."""
    if not channel_secret or not signature:
        return False
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


def _clean_response(
    text: str,
    *,
    user_text: str = "",
    is_thai: bool | None = None,
) -> str:
    """Strip leaked XML/HTML/DSML markup, excess whitespace, and Thai leaks."""
    from ..core.thai_style import clean_thai_ai_slop, strip_leaked_markup

    text = strip_leaked_markup(text or "")
    text = re.sub(r"\n{3,}", "\n\n", text)
    for _ in range(10):
        cleaned = _PROGRESS_LINE_RE.sub("\n\n", text)
        if cleaned == text:
            break
        text = cleaned
    cleaned_text = text.strip()
    if cleaned_text and _should_clean_thai(cleaned_text, is_thai):
        cleaned_text = clean_thai_ai_slop(
            cleaned_text,
            allow_empty=True,
            user_text=user_text,
        )
    return cleaned_text


def _split_message(text: str, limit: int = LINE_MAX_TEXT_LEN) -> list[str]:
    """Split text into chunks respecting natural paragraph/line/word boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    min_break = limit // 3
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        split_at = text.rfind("\n\n", min_break, limit)
        if split_at < min_break:
            split_at = text.rfind("\n", min_break, limit)
        if split_at < min_break:
            split_at = text.rfind(" ", min_break, limit)
        if split_at < min_break:
            split_at = limit
        chunks.append(text[:split_at].rstrip())
        text = text[split_at:].lstrip()
    return chunks


_LINE_VALID_RIK_MODES = ("false", "true", "auto")


def format_sticker_cue(message: dict[str, Any], *, is_thai: bool = False) -> str:
    """Translate an inbound LINE sticker event into a contextual text cue."""
    package_id = str(message.get("packageId") or "")
    sticker_id = str(message.get("stickerId") or "")
    raw_keywords = message.get("keywords") or []
    keywords = [str(k).strip() for k in raw_keywords if str(k).strip()][:6]
    sticker_text = str(message.get("text") or "").strip()

    if keywords or sticker_text:
        if is_thai:
            parts: list[str] = []
            if keywords:
                parts.append(f"สื่ออารมณ์: {', '.join(keywords)}")
            if sticker_text:
                parts.append(f"ข้อความบนสติกเกอร์: '{sticker_text}'")
            return f"[ส่งสติกเกอร์ LINE {' — '.join(parts)}]"
        parts = []
        if keywords:
            parts.append(f"mood: {', '.join(keywords)}")
        if sticker_text:
            parts.append(f"caption: '{sticker_text}'")
        return f"[Sent a LINE sticker ({' — '.join(parts)})]"

    if is_thai:
        return f"[ส่งสติกเกอร์ LINE มาให้ (package={package_id or '?'}, sticker={sticker_id or '?'})]"
    return f"[Sent a LINE sticker (package={package_id or '?'}, sticker={sticker_id or '?'})]"


def _infer_image_mime(path: str | Path) -> str:
    ext = Path(path).suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def _infer_audio_mime(fmt: str) -> str:
    f = (fmt or "").lower().lstrip(".")
    if f == "mp3":
        return "audio/mpeg"
    if f == "ogg":
        return "audio/ogg"
    if f == "wav":
        return "audio/wav"
    return "audio/mp4"


def _audio_to_m4a(data: bytes, input_fmt: str) -> bytes | None:
    """Convert WAV/OGG/MP3 bytes to M4A (AAC) via ffmpeg when available."""
    if shutil.which("ffmpeg") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", input_fmt, "-i", "pipe:0",
                "-c:a", "aac", "-b:a", "64k", "-ac", "1",
                "-movflags", "+frag_keyframe+empty_moov",
                "-f", "mp4", "pipe:1",
            ],
            input=data,
            capture_output=True,
            check=True,
            timeout=30,
        )
        return proc.stdout or None
    except Exception as exc:
        logger.debug("[LINE] ffmpeg m4a conversion failed: %s", exc)
        return None


def _is_thai() -> bool:
    try:
        from ..core import lang as _lang
        return bool(_lang.is_thai())
    except Exception:
        return False


def _config_monthly_push_cap() -> int:
    fn = getattr(config, "line_monthly_push_cap", None)
    if callable(fn):
        return int(fn())
    return config.get_int("channels", "line", "monthlyPushCap", env="LINE_MONTHLY_PUSH_CAP", default=180)


class LinePushQuota:
    """Persistent monthly Push Message counter to protect LINE OA free push limits."""

    def __init__(self, path: str | Path | None = None, monthly_cap: int | None = None) -> None:
        self._path = Path(path) if path else None
        self._monthly_cap_override = monthly_cap
        self._lock = threading.Lock()

    @property
    def cap(self) -> int:
        if self._monthly_cap_override is not None:
            return int(self._monthly_cap_override)
        return _config_monthly_push_cap()

    def _file_path(self) -> Path:
        if self._path is not None:
            return self._path
        return config.HERANDHIM_HOME / "context" / "line_push_quota.json"

    @staticmethod
    def _current_month() -> str:
        from ..core import timectx
        return timectx.now_in_bot_tz().strftime("%Y-%m")

    def _load_unlocked(self) -> dict[str, Any]:
        month = self._current_month()
        fp = self._file_path()
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("month") == month:
                    return {"month": month, "used": max(0, int(data.get("used", 0)))}
            except Exception:
                pass
        return {"month": month, "used": 0}

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        from ..core.jsonl_utils import atomic_write_json
        atomic_write_json(self._file_path(), data)

    def can_push(self, count: int = 1) -> bool:
        """Return True if *count* push messages fit within the monthly cap."""
        if count <= 0:
            return True
        cap = self.cap
        if cap <= 0:
            return True
        with self._lock:
            data = self._load_unlocked()
            return (data["used"] + count) <= cap

    def consume(self, count: int = 1) -> bool:
        """Consume *count* push messages if within cap; persist to disk."""
        if count <= 0:
            return True
        cap = self.cap
        with self._lock:
            data = self._load_unlocked()
            if cap > 0 and (data["used"] + count) > cap:
                return False
            data["used"] += count
            self._save_unlocked(data)
            return True

    def status(self) -> dict[str, Any]:
        """Return current month usage, cap, and remaining quota."""
        cap = self.cap
        with self._lock:
            data = self._load_unlocked()
            used = data["used"]
            month = data["month"]
        remaining = None if cap <= 0 else max(0, cap - used)
        return {"month": month, "used": used, "cap": cap, "remaining": remaining}


class LineMediaStore:
    """In-memory ephemeral store for outbound LINE image/audio URLs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[bytes | Path, str, float]] = {}

    def _prune_unlocked(self, now: float) -> None:
        expired = [k for k, (_, _, exp) in self._items.items() if exp <= now]
        for k in expired:
            self._items.pop(k, None)

    def register_file(self, path: str | Path, media_type: str, ttl: int = 3600) -> str:
        """Register a local file under a random 192-bit URL token."""
        token = secrets.token_urlsafe(24)
        exp = time.monotonic() + max(1, int(ttl))
        with self._lock:
            self._prune_unlocked(time.monotonic())
            self._items[token] = (Path(path), media_type, exp)
        return token

    def register_bytes(self, data: bytes, media_type: str, ttl: int = 3600) -> str:
        """Register raw media bytes under a random 192-bit URL token."""
        token = secrets.token_urlsafe(24)
        exp = time.monotonic() + max(1, int(ttl))
        with self._lock:
            self._prune_unlocked(time.monotonic())
            self._items[token] = (bytes(data), media_type, exp)
        return token

    def get(self, token: str) -> tuple[bytes | Path, str] | None:
        """Fetch registered media if token is valid and unexpired."""
        if not token or not _TOKEN_RE.match(token):
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_unlocked(now)
            item = self._items.get(token)
            if item is None:
                return None
            payload, media_type, exp = item
            if exp <= now:
                self._items.pop(token, None)
                return None
            return payload, media_type


_MEDIA_STORE = LineMediaStore()


def get_media_store() -> LineMediaStore:
    """Return the shared singleton LineMediaStore."""
    return _MEDIA_STORE


class LineBot:
    """
    LINE Messaging API channel — pure I/O layer.

    Verifies webhook signatures, parses LINE events, and routes conversations
    to the shared SessionManager under ``line:{user_id}``.
    """

    def __init__(
        self,
        session_manager: "SessionManager",
        channel_secret: str,
        channel_access_token: str,
        allowed_users: list[str] | None = None,
        public_base_url: str = "",
        monthly_push_cap: int | None = None,
        image_debounce_sec: float | None = None,
        text_debounce_sec: float = 0.0,
        burst_mode: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        quota: LinePushQuota | None = None,
        media_store: LineMediaStore | None = None,
    ) -> None:
        self._sm = session_manager
        self.channel_secret = (channel_secret or "").strip()
        self._channel_access_token = (channel_access_token or "").strip()
        self._allowed_users: set[str] = {
            str(u).strip() for u in (allowed_users or []) if str(u).strip()
        }
        self._public_base_url = (public_base_url or "").strip().rstrip("/")
        if image_debounce_sec is None:
            raw_debounce = config.get("channels", "line", "imageDebounceSec", default=DEFAULT_IMAGE_DEBOUNCE_SEC)
            image_debounce_sec = DEFAULT_IMAGE_DEBOUNCE_SEC if raw_debounce is None else float(raw_debounce)
        self._image_debounce_sec = max(0.0, float(image_debounce_sec))
        self._text_debounce_sec = max(0.0, float(text_debounce_sec or 0.0))
        resolved_mode = (burst_mode or config.line_burst_mode() or "economy").strip().lower()
        self._burst_mode = resolved_mode if resolved_mode in ("economy", "realistic") else "economy"
        self._pending_images: dict[str, dict[str, Any]] = {}
        self._pending_texts: dict[str, dict[str, Any]] = {}
        self._rt_seq: int = 0
        self._http_client = http_client
        self._owns_client = http_client is None
        self.quota = quota or LinePushQuota(monthly_cap=monthly_push_cap)
        self.media_store = media_store or get_media_store()
        self._last_seen: dict[str, float] = {}
        self._delivery_cadence = DeliveryCadenceTracker()
        self._user_id_saved: bool = False
        self._on_user_id_learned = None
        self._running: bool = False

    def _session_id(self, target_id: str) -> str:
        """Session ID for a LINE user, group, or room."""
        return f"line:{target_id}"

    def _is_allowed(self, user_id: str) -> bool:
        if not self._allowed_users:
            return True
        return bool(user_id) and user_id in self._allowed_users

    def verify_request(self, body: bytes, signature: str | None) -> bool:
        """Verify an incoming webhook request signature."""
        return verify_signature(body, signature, self.channel_secret)

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=30.0)
            self._owns_client = True
        return self._http_client

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._channel_access_token}",
            "Content-Type": "application/json",
        }

    # ── Outbound LINE Messaging API helpers ──────────────────────────────────

    async def reply_messages(self, reply_token: str, messages: list[dict[str, Any]]) -> bool:
        """Send up to 5 message objects using LINE Reply API (free, no push quota)."""
        if not reply_token or not messages:
            return False
        batch = messages[:LINE_MAX_MESSAGES_PER_CALL]
        client = self._get_client()
        try:
            resp = await client.post(
                f"{LINE_API_BASE}/message/reply",
                headers=self._auth_headers(),
                json={"replyToken": reply_token, "messages": batch},
            )
            if 200 <= resp.status_code < 300:
                return True
            logger.warning("[LINE] Reply API failed (%s): %s", resp.status_code, resp.text[:200])
            return False
        except Exception as exc:
            logger.warning("[LINE] Reply API error: %s", exc)
            return False

    async def push_messages(self, to: str, messages: list[dict[str, Any]]) -> bool:
        """Send up to 5 message objects in 1 LINE Push API call (consumes 1 push quota)."""
        if not to or not messages:
            return False
        batch = messages[:LINE_MAX_MESSAGES_PER_CALL]
        if not self.quota.can_push(1):
            st = self.quota.status()
            logger.warning(
                "[LINE] Monthly push quota reached (%s/%s in %s) — skipping push.",
                st["used"], st["cap"], st["month"],
            )
            return False
        client = self._get_client()
        try:
            resp = await client.post(
                f"{LINE_API_BASE}/message/push",
                headers=self._auth_headers(),
                json={"to": to, "messages": batch},
            )
            if 200 <= resp.status_code < 300:
                self.quota.consume(1)
                return True
            logger.warning("[LINE] Push API failed (%s): %s", resp.status_code, resp.text[:200])
            return False
        except Exception as exc:
            logger.warning("[LINE] Push API error: %s", exc)
            return False

    async def show_loading_animation(self, user_id: str, seconds: int = 20) -> None:
        """Trigger LINE 1-on-1 chat loading indicator (best-effort)."""
        if not user_id or not self._channel_access_token:
            return
        duration = max(5, min(60, int(seconds)))
        duration = (duration // 5) * 5 or 5
        client = self._get_client()
        try:
            await client.post(
                f"{LINE_API_BASE}/chat/loading/start",
                headers=self._auth_headers(),
                json={"chatId": user_id, "loadingSeconds": duration},
            )
        except Exception:
            pass

    async def send_message(self, to: str, text: str) -> bool:
        """Send a text message to *to* via Push API (used by cron/proactive/heartbeat)."""
        chunks = _split_message((text or "").strip(), limit=LINE_MAX_TEXT_LEN)
        if not chunks:
            return False
        ok_all = True
        for i in range(0, len(chunks), LINE_MAX_MESSAGES_PER_CALL):
            msgs = [{"type": "text", "text": c} for c in chunks[i:i + LINE_MAX_MESSAGES_PER_CALL]]
            if not await self.push_messages(to, msgs):
                ok_all = False
                break
        return ok_all

    def record_proactive_cadence(self, target_id: str, text: str) -> None:
        """Record a proactive LINE push in ``DeliveryCadenceTracker``."""
        sid = self._session_id(str(target_id))
        parts = [p for p in split_burst(text) if p.strip()]
        self._delivery_cadence.begin_turn(sid)
        self._delivery_cadence.record_turn_delivery(
            sid,
            bubble_count=len(parts) if parts else 1,
            ended_with_emoji=bool(parts and ends_with_emoji(parts[-1])),
        )

    async def download_message_content(self, message_id: str) -> tuple[bytes, str]:
        """Download binary content for an image/audio message from LINE Data API."""
        client = self._get_client()
        resp = await client.get(
            f"{LINE_DATA_API_BASE}/message/{message_id}/content",
            headers={"Authorization": f"Bearer {self._channel_access_token}"},
        )
        resp.raise_for_status()
        raw_ct = resp.headers.get("content-type", "application/octet-stream")
        mime = raw_ct.split(";")[0].strip().lower() or "application/octet-stream"
        return resp.content, mime

    async def send_photo(
        self,
        to: str,
        path: str,
        caption: str = "",
        reply_token: str | None = None,
    ) -> bool:
        """Send an image message (requires HTTPS ``channels.line.publicBaseUrl``)."""
        if not self._public_base_url.startswith("https://"):
            logger.warning(
                "[LINE] Cannot send photo %s: set channels.line.publicBaseUrl to an HTTPS URL "
                "(e.g. Cloudflare Tunnel / ngrok) for LINE image messages.",
                path,
            )
            return False
        img_path = Path(path)
        if not img_path.is_file():
            logger.warning("[LINE] Photo file does not exist: %s", path)
            return False
        mime = _infer_image_mime(img_path)
        token = self.media_store.register_file(img_path, mime)
        url = f"{self._public_base_url}/media/line/{token}"
        messages: list[dict[str, Any]] = [
            {"type": "image", "originalContentUrl": url, "previewImageUrl": url},
        ]
        if caption and caption.strip():
            messages.append({"type": "text", "text": caption.strip()[:LINE_MAX_TEXT_LEN]})
        return await self._send_reply_or_push(to, reply_token, messages)

    async def send_voice_bytes(
        self,
        to: str,
        data: bytes,
        fmt: str,
        *,
        caption: str = "",
        reply_token: str | None = None,
        duration_ms: int | None = None,
    ) -> bool:
        """Send raw synthesized audio bytes as a LINE audio message (+ optional text)."""
        if not self._public_base_url.startswith("https://") or not data:
            return False

        audio_data = bytes(data)
        audio_fmt = (fmt or "mp3").lower().lstrip(".")
        if audio_fmt in ("wav", "ogg"):
            converted = _audio_to_m4a(audio_data, audio_fmt)
            if converted:
                audio_data = converted
                audio_fmt = "m4a"
            else:
                logger.warning(
                    "[LINE] TTS produced %s and m4a conversion failed; falling back to text",
                    audio_fmt.upper(),
                )
                return False

        mime = _infer_audio_mime(audio_fmt)
        token = self.media_store.register_bytes(audio_data, mime)
        url = f"{self._public_base_url}/media/line/{token}"
        dur = max(500, int(duration_ms or 5000))
        messages: list[dict[str, Any]] = [
            {"type": "audio", "originalContentUrl": url, "duration": dur}
        ]
        if caption and caption.strip():
            messages.append({"type": "text", "text": caption.strip()[:LINE_MAX_TEXT_LEN]})
        return await self._send_reply_or_push(to, reply_token, messages)

    async def send_voice(
        self,
        to: str,
        voice: bytes | str,
        duration_ms: int = 5000,
        caption: str = "",
        reply_token: str | None = None,
    ) -> bool:
        """Send an audio message (requires HTTPS ``channels.line.publicBaseUrl``)."""
        if not self._public_base_url.startswith("https://"):
            logger.warning(
                "[LINE] Cannot send voice reply: channels.line.publicBaseUrl must be HTTPS."
            )
            return False

        fmt = "m4a"
        if isinstance(voice, (str, Path)):
            p = Path(voice)
            if not p.is_file():
                return False
            fmt = p.suffix.lower().lstrip(".") or "m4a"
            data = p.read_bytes()
        else:
            data = bytes(voice)

        return await self.send_voice_bytes(
            to,
            data,
            fmt,
            caption=caption,
            reply_token=reply_token,
            duration_ms=duration_ms,
        )

    # ── Identity & user capture ──────────────────────────────────────────────

    def _maybe_save_user_id(self, user_id: str) -> None:
        """Persist the first seen LINE user_id so proactive tasks know who to reach."""
        if self._user_id_saved or not user_id:
            return
        try:
            if config.get_str("channels", "line", "userId", default=""):
                self._user_id_saved = True
                return
            from ..core import local_settings
            setter = getattr(local_settings, "set_line", None)
            if callable(setter):
                setter(user_id=user_id)
                self._user_id_saved = True
                logger.info("[LINE] learned userId=%s", user_id)
            else:
                # Step 1 fallback before local_settings.set_line is wired in Step 4
                data = config.as_dict() or {}
                data.setdefault("channels", {}).setdefault("line", {})["userId"] = user_id
                path = config.config_path() or (config.HERANDHIM_HOME / "herandhim.json")
                path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                config.load(str(path), force=True)
                self._user_id_saved = True
                logger.info("[LINE] learned userId=%s", user_id)

            cb = self._on_user_id_learned
            if cb is not None:
                try:
                    cb(user_id)
                except Exception:
                    logger.warning("[LINE] user_id_learned callback failed", exc_info=True)
        except Exception as exc:
            logger.warning("[LINE] userId save errored: %s", exc)

    # ── Webhook event handling ───────────────────────────────────────────────

    @staticmethod
    def _extract_source_ids(event: dict[str, Any]) -> tuple[str, str]:
        """Return (target_id, user_id) from a LINE webhook event source."""
        source = event.get("source") or {}
        src_type = source.get("type", "user")
        user_id = str(source.get("userId") or "")
        if src_type == "group":
            target_id = str(source.get("groupId") or user_id)
        elif src_type == "room":
            target_id = str(source.get("roomId") or user_id)
        else:
            target_id = user_id
        return target_id, user_id

    async def handle_webhook_payload(self, payload: dict[str, Any]) -> None:
        """Process all events inside a parsed LINE webhook JSON body."""
        events = payload.get("events") or []
        if not isinstance(events, list):
            return
        for event in events:
            if not isinstance(event, dict):
                continue
            ev_type = event.get("type")
            try:
                if ev_type == "follow":
                    await self._handle_follow(event)
                elif ev_type == "message":
                    await self._handle_message_event(event)
            except Exception:
                logger.exception("[LINE] Error handling webhook event type=%s", ev_type)

    @staticmethod
    def _cap_line_messages(
        msg_objs: list[dict[str, Any]],
        *,
        max_total: int = LINE_MAX_MESSAGES_PER_CALL,
    ) -> list[dict[str, Any]]:
        """Keep all text + at most 1 sticker within LINE's per-call message limit."""
        if len(msg_objs) <= max_total:
            return list(msg_objs)
        text_parts = [m["text"] for m in msg_objs if m.get("type") == "text"]
        sticker_msgs = [m for m in msg_objs if m.get("type") == "sticker"][:1]
        max_text = max(1, max_total - len(sticker_msgs))
        balanced = balance_line_bubbles(text_parts, max_bubbles=max_text)
        return [{"type": "text", "text": p} for p in balanced] + sticker_msgs

    async def _send_reply_or_push(
        self, target_id: str, reply_token: str | None, messages: list[dict[str, Any]],
    ) -> bool:
        """Deliver messages via Reply API first (free) and fall back to Push API."""
        if not messages:
            return False
        first_batch = messages[:LINE_MAX_MESSAGES_PER_CALL]
        rest = messages[LINE_MAX_MESSAGES_PER_CALL:]
        sent = False
        if reply_token:
            sent = await self.reply_messages(reply_token, first_batch)
        if not sent:
            sent = await self.push_messages(target_id, first_batch)
        if sent and rest:
            for i in range(0, len(rest), LINE_MAX_MESSAGES_PER_CALL):
                await self.push_messages(target_id, rest[i:i + LINE_MAX_MESSAGES_PER_CALL])
        return sent

    def _build_welcome_message(self, agent: Any) -> dict[str, Any]:
        """Build an opening greeting + LINE quickReply starter chips."""
        from ..core.first_meet import (
            build_first_greeting,
            build_line_quick_reply,
            build_starter_chips,
        )

        is_th = _is_thai()
        greeting = ""
        starters: list[str] = []
        stage = "just_met"

        gen_fn = getattr(agent, "generate_first_greeting", None)
        if callable(gen_fn):
            try:
                res = gen_fn()
                if isinstance(res, dict) and res.get("greeting"):
                    greeting = str(res["greeting"])
                    starters = list(res.get("starters") or [])
                    stage = str(res.get("stage") or "just_met")
            except Exception:
                pass

        if not greeting:
            try:
                stage = agent.memory.relationship.get_stage()
            except Exception:
                stage = "just_met"
            if not isinstance(stage, str):
                stage = "just_met"
            from ..core import timectx as _timectx
            greeting = build_first_greeting(
                stage=stage,
                bot_name=config.get_str("companion", "companionName", default=""),
                user_name=config.get_str("companion", "userName", default=""),
                is_thai=is_th,
                bot_hour=_timectx.now_in_bot_tz().hour,
            )
            starters = build_starter_chips(stage, is_thai=is_th)

        msg_obj: dict[str, Any] = {"type": "text", "text": greeting[:LINE_MAX_TEXT_LEN]}
        qr = build_line_quick_reply(starters)
        if qr.get("items"):
            msg_obj["quickReply"] = qr
        return msg_obj

    async def _handle_follow(self, event: dict[str, Any]) -> None:
        target_id, user_id = self._extract_source_ids(event)
        reply_token = event.get("replyToken")
        if not self._is_allowed(user_id):
            logger.warning("[LINE] Rejected follow from unauthorized user_id=%s", user_id)
            return
        if user_id:
            self._maybe_save_user_id(user_id)
        sid = self._session_id(target_id or user_id)
        agent = self._sm.get_or_create(sid)
        loop = asyncio.get_running_loop()
        msg_obj = await loop.run_in_executor(None, self._build_welcome_message, agent)
        await self._send_reply_or_push(target_id or user_id, reply_token, [msg_obj])

    async def _handle_command(
        self, command_text: str, sid: str, target_id: str, reply_token: str | None,
    ) -> bool:
        """Handle slash commands mirroring TelegramBot. Returns True if handled."""
        cmd, _, arg = command_text.partition(" ")
        cmd = cmd.lower()
        if cmd == "/start":
            agent = self._sm.get_or_create(sid)
            loop = asyncio.get_running_loop()
            welcome_obj = await loop.run_in_executor(None, self._build_welcome_message, agent)
            help_footer = (
                "\n\n(คำสั่ง: /status · /reset · /compact · /clear_files)"
                if _is_thai()
                else "\n\n(Commands: /status · /reset · /compact · /clear_files)"
            )
            welcome_obj["text"] = (welcome_obj["text"] + help_footer)[:LINE_MAX_TEXT_LEN]
            await self._send_reply_or_push(target_id, reply_token, [welcome_obj])
            return True

        if cmd in ("/reset", "/clear"):
            self._sm.reset(sid)
            self._delivery_cadence.reset(sid)
            msg = (
                "🧹 ล้างประวัติแชทเรียบร้อยแล้ว เริ่มคุยใหม่ได้เลยนะ (ความทรงจำและตัวตนยังอยู่ครบ)"
                if _is_thai()
                else
                "🧹 Chat history cleared — fresh session. Long-term memory and persona are kept."
            )
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": msg}])
            return True

        if cmd == "/status":
            agent = self._sm.get_or_create(sid)
            from ..core.compaction import estimate_tokens
            q = self.quota.status()
            rem = "unlimited" if q["remaining"] is None else f"{q['remaining']}/{q['cap']}"
            msg = (
                f"📊 Session Status\n"
                f"  Session ID   : {sid}\n"
                f"  Provider     : {type(agent.provider).__name__}\n"
                f"  Skills       : {len(agent.loaded_skill_names)} loaded\n"
                f"  Memories     : {len(agent.memory.list_all())} entries\n"
                f"  History      : {len(agent.messages)} messages\n"
                f"  Est. tokens  : ~{estimate_tokens(agent.messages):,}\n"
                f"  LINE Push    : {q['used']} used this month ({rem} left)"
            )
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": msg}])
            return True

        if cmd == "/compact":
            agent = self._sm.get_or_create(sid)
            hint = arg.strip() or None
            try:
                result = agent.compact(instruction=hint)
            except Exception as exc:
                result = f"Compaction failed: {exc}"
            chunks = [{"type": "text", "text": c} for c in _split_message(result, LINE_MAX_TEXT_LEN)]
            await self._send_reply_or_push(target_id, reply_token, chunks)
            return True

        if cmd == "/clear_files":
            count = config.clear_files()
            msg = f"Cleared {count} file(s) from the downloads folder."
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": msg}])
            return True

        return False

    async def _remember_their_photo(self, agent, image_part: dict[str, Any]) -> None:
        """Describe a photo the user sent in one line and store in long-term memory."""
        try:
            provider = getattr(agent, "provider", None)
            if provider is None or not getattr(provider, "supports_images", False):
                return
            loop = asyncio.get_running_loop()

            def _describe() -> str:
                r = provider.chat(
                    messages=[{
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Describe this photo in ONE short line (max 15 words) — "
                                    "what/where/mood. Output only the line."
                                ),
                            },
                            image_part,
                        ],
                    }],
                    tools=[],
                    temperature=0.2,
                    max_tokens=60,
                )
                return (r.choices[0].message.content or "").strip()

            desc = await loop.run_in_executor(None, _describe)
            if not desc:
                return
            if isinstance(image_part.get("image_url"), dict):
                image_part["image_url"]["summary"] = desc
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            agent.memory.remember(
                f"Photo they sent me on {stamp[:10]}: {desc}",
                key=f"their_photo_{stamp}",
            )
            try:
                from ..core.image_gen.photo_album import PhotoAlbum
                url = str((image_part.get("image_url") or {}).get("url") or "")
                if url.startswith("data:"):
                    PhotoAlbum().add_user_photo_data_url(url, caption=desc)
            except Exception:
                pass
            logger.info("[LINE] remembered their photo: %s", desc[:60])
        except Exception as exc:
            logger.debug("[LINE] photo memory skipped: %s", exc)

    def _register_file_sender(self, loop: asyncio.AbstractEventLoop, target_id: str) -> None:
        """Register sync callbacks so agent photo/voice tools can deliver to LINE."""
        from ..core.tools import set_photo_sender, set_voice_sender

        sid = self._session_id(target_id)

        def _photo_sender(path: str, caption: str = "") -> None:
            future = asyncio.run_coroutine_threadsafe(
                self.send_photo(target_id, path, caption=caption), loop
            )
            future.result(timeout=60)

        def _voice_sender(path: str, caption: str = "") -> None:
            async def _do_send() -> None:
                ok = await self.send_voice(target_id, path, caption=caption)
                if not ok:
                    raise RuntimeError("LINE voice send unavailable or failed")

            future = asyncio.run_coroutine_threadsafe(_do_send(), loop)
            future.result(timeout=60)

        set_photo_sender(sid, _photo_sender)
        set_voice_sender(sid, _voice_sender)

    def _line_reply_in_kind_mode(self) -> str:
        from ..core import tts as _tts
        val = config.get("channels", "line", "replyInKindVoice", default=None)
        if val is None or val == "":
            return _tts.reply_in_kind_mode()
        if isinstance(val, bool):
            return "true" if val else "false"
        norm = str(val).strip().lower()
        return norm if norm in _LINE_VALID_RIK_MODES else _tts.reply_in_kind_mode()

    async def _maybe_send_voice_reply(
        self, target_id: str, text: str, reply_token: str | None,
    ) -> bool:
        """Reply to a voice message with synthesized speech if HTTPS URL & TTS work."""
        if not self._public_base_url.startswith("https://"):
            return False

        from ..core import tts

        try:
            mode = self._line_reply_in_kind_mode()
            if mode == "false":
                return False
            if not tts.should_voice_reply(text):
                return False
            speech = tts.strip_for_speech(text)
            if not speech:
                return False
            clip = await tts.synthesize_async(speech)
            if clip is None:
                return False

            duration_ms = max(1500, min(60000, len(speech) * 140))
            return await self.send_voice_bytes(
                target_id,
                clip.data,
                clip.format,
                reply_token=reply_token,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            logger.warning("[LINE] Voice reply failed (%s); falling back to text", exc)
            return False

    async def _maybe_send_voice_surprise(
        self,
        target_id: str,
        sid: str,
        agent: Any,
        text: str,
        reply_token: str | None,
        *,
        user_text: str = "",
    ) -> bool:
        """Send a special-moment emotional Thai/multilingual voice note if eligible."""
        if not self._public_base_url.startswith("https://"):
            return False
        try:
            from ..core import safety as _safety
            from ..core import timectx, tts

            if user_text and _safety.detect_crisis(user_text):
                return False

            stage = "dating"
            try:
                stage = agent.memory.relationship.get_stage()
            except Exception:
                stage = "dating"

            cur_dt = timectx.now_in_bot_tz()
            flags_fn = getattr(agent, "is_special_voice_moment", None)
            flags = flags_fn(now=cur_dt, user_text=user_text) if callable(flags_fn) else {}
            decision = tts.evaluate_voice_surprise(
                text,
                session_id=sid,
                hour=cur_dt.hour,
                user_high_distress=bool(flags.get("user_high_distress", False)),
                is_birthday=bool(flags.get("is_birthday", False)),
                is_anniversary=bool(flags.get("is_anniversary", False)),
                stage=stage,
            )
            if not decision.get("send_voice"):
                return False

            speech = str(decision.get("speech_text") or "").strip()
            if not speech:
                return False
            clip = await tts.synthesize_async(speech)
            if clip is None:
                return False
            duration_ms = max(1500, min(60000, len(speech) * 140))
            sent = await self.send_voice_bytes(
                target_id,
                clip.data,
                clip.format,
                reply_token=reply_token,
                duration_ms=duration_ms,
            )
            if sent:
                tts.VoiceSurpriseLedger().record_sent(sid, reason=str(decision.get("reason") or ""))
            return sent
        except Exception as exc:
            logger.debug("[LINE] Voice surprise skipped (%s); falling back to text", exc)
            return False

    async def _transcribe_audio_message(
        self, message_id: str, target_id: str, reply_token: str | None,
    ) -> str | None:
        """Download a LINE audio message and transcribe it with core.stt."""
        from ..core.stt import no_key_message, transcribe_bytes_async

        try:
            audio_bytes, mime = await self.download_message_content(message_id)
        except Exception as exc:
            logger.warning("[LINE] Failed to download audio %s: %s", message_id, exc)
            return None

        if mime in ("application/octet-stream", ""):
            mime = "audio/mp4"

        try:
            transcript = await transcribe_bytes_async(audio_bytes, mime)
        except Exception as exc:
            logger.warning("[LINE] Audio transcription failed: %s", exc)
            await self._send_reply_or_push(
                target_id, reply_token, [{"type": "text", "text": f"Voice transcription failed: {exc}"}],
            )
            return None

        if transcript is None:
            await self._send_reply_or_push(
                target_id, reply_token, [{"type": "text", "text": no_key_message()}],
            )
            return None

        if not transcript.strip():
            msg = (
                "เมื่อกี้เสียงไม่ค่อยชัดเลย ลองพูดใหม่อีกทีได้ไหม"
                if _is_thai()
                else "Could not recognise any speech in the audio."
            )
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": msg}])
            return None

        return transcript

    def _next_rt_seq(self) -> int:
        self._rt_seq += 1
        return self._rt_seq

    @staticmethod
    def _pick_latest_reply_token(
        rt_a: str | None,
        seq_a: int,
        rt_b: str | None,
        seq_b: int,
    ) -> str | None:
        if rt_a and rt_b:
            return rt_a if seq_a >= seq_b else rt_b
        return rt_a or rt_b

    def _pop_pending_images(self, target_id: str) -> tuple[list[dict[str, Any]], str | None, int]:
        """Pop any debounced inbound images for *target_id* and cancel their timer."""
        buf = self._pending_images.pop(target_id, None)
        if not buf:
            return [], None, 0
        task = buf.get("task")
        if task is not None and not task.done():
            task.cancel()
        return list(buf.get("images") or []), buf.get("reply_token"), int(buf.get("rt_seq") or 0)

    def _pop_pending_texts(self, target_id: str) -> tuple[list[str], str | None, int]:
        """Pop any debounced inbound text bubbles for *target_id* and cancel their timer."""
        buf = self._pending_texts.pop(target_id, None)
        if not buf:
            return [], None, 0
        task = buf.get("task")
        if task is not None and not task.done():
            task.cancel()
        return list(buf.get("texts") or []), buf.get("reply_token"), int(buf.get("rt_seq") or 0)

    async def _delayed_image_flush(self, target_id: str) -> None:
        """Flush buffered images after the debounce window if no caption arrived."""
        try:
            await asyncio.sleep(self._image_debounce_sec)
        except asyncio.CancelledError:
            return

        buf = self._pending_images.pop(target_id, None)
        if not buf:
            return
        buffered_texts, text_rt, text_seq = self._pop_pending_texts(target_id)
        latest_rt = self._pick_latest_reply_token(
            buf.get("reply_token"),
            int(buf.get("rt_seq") or 0),
            text_rt,
            text_seq,
        )
        await self._process_turn(
            target_id=target_id,
            user_id=buf.get("user_id", ""),
            source_type=buf.get("source_type", "user"),
            reply_token=latest_rt,
            user_text="\n".join(buffered_texts),
            image_parts=list(buf.get("images") or []),
            has_voice=False,
        )

    async def _delayed_text_flush(self, target_id: str) -> None:
        """Flush coalesced multi-bubble inbound text after the debounce window."""
        try:
            await asyncio.sleep(self._text_debounce_sec)
        except asyncio.CancelledError:
            return

        buf = self._pending_texts.pop(target_id, None)
        if not buf:
            return
        buffered_imgs, img_rt, img_seq = self._pop_pending_images(target_id)
        latest_rt = self._pick_latest_reply_token(
            buf.get("reply_token"),
            int(buf.get("rt_seq") or 0),
            img_rt,
            img_seq,
        )
        await self._process_turn(
            target_id=target_id,
            user_id=buf.get("user_id", ""),
            source_type=buf.get("source_type", "user"),
            reply_token=latest_rt,
            user_text="\n".join(buf.get("texts") or []),
            image_parts=buffered_imgs,
            has_voice=False,
        )

    async def _handle_message_event(self, event: dict[str, Any]) -> None:
        target_id, user_id = self._extract_source_ids(event)
        reply_token = event.get("replyToken")
        source_type = str((event.get("source") or {}).get("type", "user"))
        if not target_id:
            return

        if not self._is_allowed(user_id):
            logger.warning("[LINE] Rejected user_id=%s", user_id or "unknown")
            deny = (
                "ขอโทษนะ บัญชีนี้ยังไม่ได้รับอนุญาตให้ใช้งานบอทนี้"
                if _is_thai()
                else "Sorry, you are not authorised to use this bot."
            )
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": deny}])
            return

        if user_id:
            self._maybe_save_user_id(user_id)

        message = event.get("message") or {}
        msg_type = message.get("type", "")
        message_id = str(message.get("id") or "")

        user_text = ""
        image_parts: list[dict[str, Any]] = []
        has_voice = False

        if msg_type == "text":
            user_text = (message.get("text") or "").strip()
            if not user_text:
                return
        elif msg_type == "image":
            if not message_id:
                return
            try:
                img_bytes, mime = await self.download_message_content(message_id)
            except Exception as exc:
                logger.warning("[LINE] Failed to download image %s: %s", message_id, exc)
                return
            if not mime.startswith("image/"):
                mime = "image/jpeg"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            image_part = {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
            if self._image_debounce_sec > 0:
                buf = self._pending_images.get(target_id)
                if buf is None:
                    buf = {"images": [], "reply_token": reply_token, "rt_seq": 0, "user_id": user_id,
                           "source_type": source_type, "task": None}
                    self._pending_images[target_id] = buf
                prev_task = buf.get("task")
                if prev_task is not None and not prev_task.done():
                    prev_task.cancel()
                buf["images"].append(image_part)
                if reply_token:
                    buf["reply_token"] = reply_token
                    buf["rt_seq"] = self._next_rt_seq()
                buf["user_id"] = user_id or buf.get("user_id", "")
                buf["source_type"] = source_type
                buf["task"] = asyncio.create_task(self._delayed_image_flush(target_id))
                return
            image_parts.append(image_part)
        elif msg_type == "audio":
            if not message_id:
                return
            has_voice = True
            transcript = await self._transcribe_audio_message(message_id, target_id, reply_token)
            if transcript is None:
                return
            user_text = transcript
        elif msg_type == "sticker":
            user_text = format_sticker_cue(message, is_thai=_is_thai())
        else:
            return

        sid = self._session_id(target_id)
        if msg_type == "text" and user_text.startswith("/"):
            self._pop_pending_images(target_id)
            self._pop_pending_texts(target_id)
            if await self._handle_command(user_text, sid, target_id, reply_token):
                return

        if msg_type == "text" and self._text_debounce_sec > 0:
            buf = self._pending_texts.get(target_id)
            if buf is None:
                buf = {
                    "texts": [],
                    "reply_token": reply_token,
                    "rt_seq": 0,
                    "user_id": user_id,
                    "source_type": source_type,
                    "task": None,
                }
                self._pending_texts[target_id] = buf
            prev_task = buf.get("task")
            if prev_task is not None and not prev_task.done():
                prev_task.cancel()
            buf["texts"].append(user_text)
            if reply_token:
                buf["reply_token"] = reply_token
                buf["rt_seq"] = self._next_rt_seq()
            buf["user_id"] = user_id or buf.get("user_id", "")
            buf["source_type"] = source_type
            buf["task"] = asyncio.create_task(self._delayed_text_flush(target_id))
            return

        buffered_texts, text_rt, text_seq = self._pop_pending_texts(target_id)
        if buffered_texts:
            user_text = "\n".join(buffered_texts + ([user_text] if user_text else []))

        buffered_imgs, buffered_rt, img_seq = self._pop_pending_images(target_id)
        combined_images = buffered_imgs + image_parts
        cur_seq = self._next_rt_seq() if reply_token else 0
        effective_reply_token = self._pick_latest_reply_token(
            reply_token,
            cur_seq,
            self._pick_latest_reply_token(text_rt, text_seq, buffered_rt, img_seq),
            max(text_seq, img_seq),
        )

        await self._process_turn(
            target_id=target_id,
            user_id=user_id,
            source_type=source_type,
            reply_token=effective_reply_token,
            user_text=user_text,
            image_parts=combined_images,
            has_voice=has_voice,
            user_sent_sticker=(msg_type == "sticker"),
        )

    async def _process_turn(
        self,
        *,
        target_id: str,
        user_id: str,
        source_type: str,
        reply_token: str | None,
        user_text: str,
        image_parts: list[dict[str, Any]],
        has_voice: bool,
        user_sent_sticker: bool = False,
    ) -> None:
        sid = self._session_id(target_id)
        agent = self._sm.get_or_create(sid)
        is_companion = bool(
            getattr(agent, "soul_instruction", "") or getattr(agent, "persona_instruction", "")
        )

        if is_companion and image_parts:
            for img_part in image_parts:
                asyncio.create_task(self._remember_their_photo(agent, img_part))

        reply_in_kind = has_voice and self._line_reply_in_kind_mode() != "false"

        early_gap_seconds: float | None = None
        prev_ts_early = self._last_seen.get(target_id)
        if prev_ts_early is not None:
            early_gap_seconds = max(0.0, time.time() - prev_ts_early)
        early_crisis = False
        if is_companion and user_text:
            try:
                from ..core import safety as _safety
                early_crisis = bool(_safety.detect_crisis(user_text))
            except Exception:
                pass
        prev_life = getattr(agent, "_last_life_status", None)
        prev_avail = str(prev_life.get("availability") or "free") if isinstance(prev_life, dict) else "free"
        early_cold_or_busy = is_companion and is_cold_or_busy_pacing(
            availability=prev_avail,
            gap_seconds=early_gap_seconds,
            skip_long_pause=early_crisis,
        )

        if source_type == "user" and user_id and not early_cold_or_busy:
            asyncio.create_task(
                self.show_loading_animation(user_id, seconds=line_loading_seconds(len(user_text)))
            )

        gap_seconds: float | None = None
        llm_elapsed = 0.0
        try:
            async with self._sm.acquire(sid):
                if is_companion:
                    now_ts = time.time()
                    prev_ts = self._last_seen.get(target_id)
                    self._last_seen[target_id] = now_ts
                    gap_note = ""
                    if prev_ts is not None:
                        gap_seconds = max(0.0, now_ts - prev_ts)
                        mins = gap_seconds / 60.0
                        if mins >= 20:
                            gap_note = humanize_gap(mins)
                    agent._gap_note = gap_note
                    from ..core import proactive_state as _pstate
                    agent._ignored_count = _pstate.unanswered(sid)
                    _pstate.clear(sid)

                queued = agent.consume_attachments() if hasattr(agent, "consume_attachments") else []
                all_attachments = list(queued) + list(image_parts)

                if all_attachments:
                    if is_companion:
                        placeholder = (
                            "（ส่งรูปภาพมาให้ดู ช่วยดูแล้วตอบกลับอย่างเป็นธรรมชาติ）"
                            if _is_thai()
                            else "（I sent you a photo — take a look and respond naturally）"
                        )
                    else:
                        placeholder = "What's in this image?"
                    chat_input: Any = [
                        {"type": "text", "text": user_text or placeholder},
                        *all_attachments,
                    ]
                else:
                    chat_input = user_text

                loop = asyncio.get_running_loop()
                self._register_file_sender(loop, target_id)
                turn_start = time.monotonic()
                reply = await loop.run_in_executor(None, agent.chat, chat_input)
                llm_elapsed = max(0.0, time.monotonic() - turn_start)
        except Exception as exc:
            logger.exception("[LINE] Agent error")
            await self._send_reply_or_push(
                target_id, reply_token, [{"type": "text", "text": f"Sorry, something went wrong: {exc}"}],
            )
            return

        if not reply:
            return

        cleaned = _clean_response(
            reply,
            user_text=user_text,
            is_thai=(is_companion and _is_thai()),
        )
        if not cleaned:
            return

        raw_pace = getattr(getattr(agent, "_last_influence_hints", None), "typing_pace_multiplier", 1.0)
        pace_mult = float(raw_pace) if isinstance(raw_pace, (int, float)) else 1.0
        life_status = getattr(agent, "_last_life_status", None)
        if not isinstance(life_status, dict):
            life_status = {}
        availability = str(life_status.get("availability") or "free")
        busy_mode_active = bool(getattr(agent, "_last_busy_mode_active", False))

        crisis_or_distress = False
        conflict_active = False
        if is_companion:
            try:
                from ..core import safety as _safety
                crisis_or_distress = bool(
                    (user_text and _safety.detect_crisis(user_text))
                    or getattr(agent, "_last_user_high_distress", False)
                )
                if hasattr(agent, "memory") and hasattr(agent.memory, "conflict"):
                    conflict_active = bool(
                        agent.memory.conflict.is_active(sensitivity=config.conflict_sensitivity())
                    )
            except Exception:
                pass
        skip_imperfection = crisis_or_distress or conflict_active

        if is_companion:
            try:
                target_delay = float(
                    reply_delay(
                        reply,
                        pace_multiplier=pace_mult,
                        availability=availability,
                        gap_seconds=gap_seconds,
                        context_aware=True,
                        skip_long_pause=crisis_or_distress,
                    )
                )
            except Exception:
                target_delay = 0.0
            if target_delay > 0.0:
                remaining_wait = max(0.0, target_delay - llm_elapsed)
                if reply_token:
                    # Keep total turn latency comfortably inside LINE replyToken lifetime (~30-50s)
                    remaining_wait = min(remaining_wait, max(0.0, 32.0 - llm_elapsed))
                is_cold_busy = is_cold_or_busy_pacing(
                    availability=availability,
                    gap_seconds=gap_seconds,
                    skip_long_pause=crisis_or_distress,
                )
                try:
                    if is_cold_busy and remaining_wait > 0.0:
                        typing_tail = min(
                            remaining_wait,
                            max(2.5, min(5.5, estimate_typing_seconds(cleaned, pace_multiplier=pace_mult) + 1.5)),
                        )
                        idle_wait = max(0.0, remaining_wait - typing_tail)
                        if idle_wait > 0.0:
                            await asyncio.sleep(idle_wait)
                        if source_type == "user" and user_id:
                            asyncio.create_task(
                                self.show_loading_animation(
                                    user_id, seconds=line_loading_seconds(len(cleaned)),
                                )
                            )
                        if typing_tail > 0.0:
                            await asyncio.sleep(typing_tail)
                    elif remaining_wait > 0.0:
                        if early_cold_or_busy and source_type == "user" and user_id:
                            asyncio.create_task(
                                self.show_loading_animation(
                                    user_id, seconds=line_loading_seconds(len(cleaned)),
                                )
                            )
                        await asyncio.sleep(remaining_wait)
                except Exception:
                    pass

        if is_companion and busy_mode_active and availability in ("busy", "commuting", "sleeping"):
            try:
                from ..core import life_sim as _life_sim
                _life_sim.enqueue_delayed_callback(
                    session_id=sid,
                    channel="line",
                    target_id=target_id,
                    topic_summary=user_text or "earlier chat",
                    next_free_hhmm=str(life_status.get("next_free_time") or ""),
                )
            except Exception:
                logger.debug("[LINE] Failed to enqueue delayed callback", exc_info=True)

        if reply_in_kind and await self._maybe_send_voice_reply(target_id, cleaned, reply_token):
            return
        if is_companion and not reply_in_kind and await self._maybe_send_voice_surprise(
            target_id, sid, agent, cleaned, reply_token, user_text=user_text
        ):
            return

        dom_emo = ""
        turn_idx = 0
        if is_companion:
            try:
                if hasattr(agent, "memory") and hasattr(agent.memory, "emotion_state"):
                    dom_emo = agent.memory.emotion_state.dominant_emotion()[0]
            except Exception:
                pass

            is_th = _is_thai()
            turn_idx = self._delivery_cadence.begin_turn(sid)
            parts = [p[:LINE_MAX_TEXT_LEN] for p in split_burst(cleaned) if p.strip()]
            if self._burst_mode == "economy":
                parts = balance_line_bubbles(parts, max_bubbles=3)
            raw_bubble_count = len(parts)
            if not crisis_or_distress:
                user_short = is_short_or_closing_user_turn(user_text) if is_th else False
                parts = vary_bubble_rhythm(
                    parts,
                    self._delivery_cadence.recent_bubble_counts(sid),
                    is_thai=is_th,
                    user_short_turn=user_short,
                )
            if is_th and not crisis_or_distress:
                parts = regulate_thai_trailing_emoji(
                    parts,
                    self._delivery_cadence.recent_emoji_endings(sid),
                    emotion=dom_emo,
                    is_thai=True,
                )
            if raw_bubble_count > 1 and len(parts) == 1:
                sync_last_assistant_message(agent, parts[0])
            self._delivery_cadence.record_turn_delivery(
                sid,
                bubble_count=len(parts),
                ended_with_emoji=bool(parts and ends_with_emoji(parts[-1])),
            )
            parts = maybe_add_typo_correction(
                parts,
                enabled=config.human_imperfection_enabled() and not skip_imperfection,
                is_thai=is_th,
            )
        else:
            parts = _split_message(cleaned, limit=LINE_MAX_TEXT_LEN)

        if not parts:
            return

        msg_objs: list[dict[str, Any]] = [{"type": "text", "text": p} for p in parts]
        if is_companion and len(msg_objs) < LINE_MAX_MESSAGES_PER_CALL:
            sticker = pick_line_sticker(
                cleaned,
                emotion=dom_emo,
                enabled=config.line_send_stickers() and not skip_imperfection,
                session_id=sid,
                user_sent_sticker=user_sent_sticker,
                turn_index=turn_idx,
                tracker=self._delivery_cadence,
            )
            if sticker:
                msg_objs.append(sticker)

        if is_companion and self._burst_mode == "realistic" and len(msg_objs) > 1:
            if reply_token:
                if self.quota.can_push(len(msg_objs) - 1):
                    replied_first = await self.reply_messages(reply_token, [msg_objs[0]])
                    if replied_first:
                        for nxt in msg_objs[1:]:
                            nxt_len = len(str(nxt.get("text") or "")) if nxt.get("type") == "text" else 12
                            if source_type == "user" and user_id:
                                asyncio.create_task(
                                    self.show_loading_animation(
                                        user_id, seconds=line_loading_seconds(nxt_len),
                                    )
                                )
                            await asyncio.sleep(
                                estimate_typing_seconds(str(nxt.get("text") or "ok"), pace_multiplier=pace_mult)
                            )
                            await self.push_messages(target_id, [nxt])
                        return
                else:
                    bundled = self._cap_line_messages(msg_objs)
                    if await self.reply_messages(reply_token, bundled):
                        return

            # Reply token absent/expired: only push sequentially if full burst fits quota;
            # otherwise bundle all bubbles into one Push API call (1 quota) so nothing is dropped.
            if self.quota.can_push(len(msg_objs)):
                sent_first = await self.push_messages(target_id, [msg_objs[0]])
                if sent_first:
                    for nxt in msg_objs[1:]:
                        nxt_len = len(str(nxt.get("text") or "")) if nxt.get("type") == "text" else 12
                        if source_type == "user" and user_id:
                            asyncio.create_task(
                                self.show_loading_animation(
                                    user_id, seconds=line_loading_seconds(nxt_len),
                                )
                            )
                        await asyncio.sleep(
                            estimate_typing_seconds(str(nxt.get("text") or "ok"), pace_multiplier=pace_mult)
                        )
                        await self.push_messages(target_id, [nxt])
                return

            bundled = self._cap_line_messages(msg_objs)
            await self.push_messages(target_id, bundled)
            return

        if is_companion and len(msg_objs) > 4:
            text_parts = [m["text"] for m in msg_objs if m.get("type") == "text"]
            sticker_msgs = [m for m in msg_objs if m.get("type") == "sticker"]
            text_parts = balance_line_bubbles(text_parts, max_bubbles=3)
            msg_objs = [{"type": "text", "text": p} for p in text_parts] + sticker_msgs[:1]
        await self._send_reply_or_push(target_id, reply_token, msg_objs)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start_async(self) -> None:
        self._running = True
        logger.info("[LINE] Channel ready (session prefix: line:*)")

    async def stop_async(self) -> None:
        self._running = False
        for buf in self._pending_images.values():
            task = buf.get("task")
            if task is not None and not task.done():
                task.cancel()
        self._pending_images.clear()
        for buf in self._pending_texts.values():
            task = buf.get("task")
            if task is not None and not task.done():
                task.cancel()
        self._pending_texts.clear()
        if self._owns_client and self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None
        logger.info("[LINE] Channel stopped.")


def create_line_bot(session_manager: "SessionManager") -> LineBot:
    """Create a LineBot from herandhim.json / env vars."""
    secret_fn = getattr(config, "line_channel_secret", None)
    token_fn = getattr(config, "line_channel_access_token", None)
    allowed_fn = getattr(config, "line_allowed_users", None)
    pub_fn = getattr(config, "line_public_base_url", None)

    secret = secret_fn() if callable(secret_fn) else config.get_str(
        "channels", "line", "channelSecret", env="LINE_CHANNEL_SECRET",
    )
    token = token_fn() if callable(token_fn) else config.get_str(
        "channels", "line", "channelAccessToken", env="LINE_CHANNEL_ACCESS_TOKEN",
    )
    if not secret or not token:
        raise ValueError(
            "LINE channelSecret / channelAccessToken not set "
            "(env LINE_CHANNEL_SECRET + LINE_CHANNEL_ACCESS_TOKEN or channels.line)"
        )
    allowed_users = allowed_fn() if callable(allowed_fn) else config.get_list(
        "channels", "line", "allowedUsers", env="LINE_ALLOWED_USERS",
    )
    public_base_url = pub_fn() if callable(pub_fn) else config.get_str(
        "channels", "line", "publicBaseUrl", env="LINE_PUBLIC_BASE_URL", default="",
    ).strip().rstrip("/")
    monthly_cap = _config_monthly_push_cap()

    return LineBot(
        session_manager=session_manager,
        channel_secret=secret,
        channel_access_token=token,
        allowed_users=[str(u) for u in allowed_users] if allowed_users else None,
        public_base_url=public_base_url,
        monthly_push_cap=monthly_cap,
        text_debounce_sec=config.line_text_debounce_sec(),
        burst_mode=config.line_burst_mode(),
    )
