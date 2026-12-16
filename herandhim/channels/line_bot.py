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
from datetime import datetime
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx

from .. import config
from ..core.humanize import humanize_gap, reply_delay, split_burst

if TYPE_CHECKING:
    from ..session_manager import SessionManager

logger = logging.getLogger(__name__)

LINE_API_BASE = "https://api.line.me/v2/bot"
LINE_DATA_API_BASE = "https://api-data.line.me/v2/bot"
LINE_MAX_TEXT_LEN = 5000
LINE_MAX_MESSAGES_PER_CALL = 5

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_LEAKED_TOOL_RE = re.compile(
    r"<\s*\|?\s*(?:DSML|antml)\s*\|\s*function_calls[^>]*>"
    r"[\s\S]*?"
    r"<\s*/\s*\|?\s*(?:DSML|antml)\s*\|\s*function_calls\s*>",
    re.IGNORECASE,
)
_PROGRESS_LINE_RE = re.compile(r"\n\n.{0,60}[：:]\s*\n\n")


def verify_signature(body: bytes, signature: str | None, channel_secret: str) -> bool:
    """Verify LINE Messaging API ``X-Line-Signature`` header using HMAC-SHA256."""
    if not channel_secret or not signature:
        return False
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


def _clean_response(text: str) -> str:
    """Strip leaked tool-call XML/DSML markup and excess whitespace."""
    text = _LEAKED_TOOL_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    for _ in range(10):
        cleaned = _PROGRESS_LINE_RE.sub("\n\n", text)
        if cleaned == text:
            break
        text = cleaned
    return text.strip()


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
        return datetime.now().strftime("%Y-%m")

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
        fp = self._file_path()
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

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
        self._http_client = http_client
        self._owns_client = http_client is None
        self.quota = quota or LinePushQuota(monthly_cap=monthly_push_cap)
        self.media_store = media_store or get_media_store()
        self._last_seen: dict[str, float] = {}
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
        """Send up to 5 message objects using LINE Push API, respecting push quota."""
        if not to or not messages:
            return False
        batch = messages[:LINE_MAX_MESSAGES_PER_CALL]
        if not self.quota.can_push(len(batch)):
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
                self.quota.consume(len(batch))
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

    async def _handle_follow(self, event: dict[str, Any]) -> None:
        target_id, user_id = self._extract_source_ids(event)
        reply_token = event.get("replyToken")
        if not self._is_allowed(user_id):
            logger.warning("[LINE] Rejected follow from unauthorized user_id=%s", user_id)
            return
        if user_id:
            self._maybe_save_user_id(user_id)
        sid = self._session_id(target_id or user_id)
        self._sm.get_or_create(sid)
        welcome = (
            "สวัสดี~ ดีใจที่ได้มาคุยกันใน LINE นะ ทักมาคุยได้ตลอดเลย"
            if _is_thai()
            else "Hi! So happy to chat with you on LINE now. Message me anytime~"
        )
        await self._send_reply_or_push(target_id or user_id, reply_token, [{"type": "text", "text": welcome}])

    async def _handle_command(
        self, command_text: str, sid: str, target_id: str, reply_token: str | None,
    ) -> bool:
        """Handle slash commands mirroring TelegramBot. Returns True if handled."""
        cmd, _, arg = command_text.partition(" ")
        cmd = cmd.lower()
        if cmd == "/start":
            self._sm.get_or_create(sid)
            msg = (
                "สวัสดี~ ส่งข้อความ รูปภาพ ข้อความเสียง หรือสติกเกอร์มาคุยกันได้เลยนะ\n\n"
                "คำสั่งที่ใช้ได้:\n"
                "  /status — ดูสถานะแชทและโควต้า LINE Push\n"
                "  /reset หรือ /clear — ล้างประวัติแชทเริ่มคุยใหม่ (ความทรงจำยังอยู่)\n"
                "  /compact [คำแนะนำ] — สรุปย่อประวัติแชท\n"
                "  /clear_files — ลบไฟล์ที่ดาวน์โหลดไว้"
                if _is_thai()
                else
                "👋 Hi! Send me messages, photos, voice notes, or stickers.\n\n"
                "Commands:\n"
                "  /status       — show session & LINE push quota\n"
                "  /reset        — start fresh (keeps memory & persona)\n"
                "  /compact      — compact conversation history\n"
                "  /clear_files  — delete downloaded files"
            )
            await self._send_reply_or_push(target_id, reply_token, [{"type": "text", "text": msg}])
            return True

        if cmd in ("/reset", "/clear"):
            self._sm.reset(sid)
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

    async def _handle_message_event(self, event: dict[str, Any]) -> None:
        target_id, user_id = self._extract_source_ids(event)
        reply_token = event.get("replyToken")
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
        if msg_type != "text":
            return

        user_text = (message.get("text") or "").strip()
        if not user_text:
            return

        sid = self._session_id(target_id)
        if user_text.startswith("/") and await self._handle_command(user_text, sid, target_id, reply_token):
            return

        agent = self._sm.get_or_create(sid)
        is_companion = bool(
            getattr(agent, "soul_instruction", "") or getattr(agent, "persona_instruction", "")
        )

        if is_companion:
            now_ts = time.time()
            prev_ts = self._last_seen.get(target_id)
            self._last_seen[target_id] = now_ts
            gap_note = ""
            if prev_ts:
                mins = (now_ts - prev_ts) / 60.0
                if mins >= 20:
                    gap_note = humanize_gap(mins)
            agent._gap_note = gap_note
            from ..core import proactive_state as _pstate
            agent._ignored_count = _pstate.unanswered(sid)
            _pstate.clear(sid)

        if (event.get("source") or {}).get("type", "user") == "user" and user_id:
            asyncio.create_task(self.show_loading_animation(user_id))

        try:
            async with self._sm.acquire(sid):
                loop = asyncio.get_running_loop()
                reply = await loop.run_in_executor(None, agent.chat, user_text)
        except Exception as exc:
            logger.exception("[LINE] Agent error")
            await self._send_reply_or_push(
                target_id, reply_token, [{"type": "text", "text": f"Sorry, something went wrong: {exc}"}],
            )
            return

        if not reply:
            return

        cleaned = _clean_response(reply)
        if not cleaned:
            return

        if is_companion:
            try:
                await asyncio.sleep(min(reply_delay(reply), 5.0))
            except Exception:
                pass
            parts = [p[:LINE_MAX_TEXT_LEN] for p in split_burst(cleaned) if p.strip()]
        else:
            parts = _split_message(cleaned, limit=LINE_MAX_TEXT_LEN)

        if not parts:
            return

        msg_objs = [{"type": "text", "text": p} for p in parts]
        await self._send_reply_or_push(target_id, reply_token, msg_objs)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start_async(self) -> None:
        self._running = True
        logger.info("[LINE] Channel ready (session prefix: line:*)")

    async def stop_async(self) -> None:
        self._running = False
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
    )
