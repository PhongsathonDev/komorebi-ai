"""
Agent — the core reasoning loop for HerAndHim.

Responsibilities
----------------
  - Maintain conversation history (messages list)
  - Build the per-session tool set and dispatch tool calls
  - Three-tier progressive skill loading (catalog → instructions → resources)
  - Trigger context compaction (auto or manual)
  - Interface with memory (MemoryManager) and knowledge (KnowledgeRAG)

What this class is NOT responsible for
---------------------------------------
  - Session lifecycle (→ SessionManager)
  - Persistence across restarts (→ PersistentAgent subclass)
  - I/O channels like Telegram (→ channels/)
  - Scheduling (→ scheduler/)
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config
from .compaction import (
    DEFAULT_AUTO_THRESHOLD_TOKENS,
    DEFAULT_RECENT_KEEP,
    estimate_tokens,
)
from .compaction import (
    compact as _do_compact,
)
from .knowledge.rag import KnowledgeRAG
from .llm.base import LLMProvider
from .memory.manager import MemoryManager
from .memory.temporal_index import TimelineEvent
from .skill_loader import SkillRegistry
from .tools import (
    AVAILABLE_TOOLS,
    BUCKET_LIST_TOOLS,
    CO_EXPERIENCE_TOOLS,
    CRON_TOOLS,
    KNOWLEDGE_TOOL,
    MEMORY_TOOLS,
    META_SKILL_TOOLS,
    MULTI_SEARCH_TOOL,
    PERSONAL_DATE_TOOLS,
    PRIMITIVE_TOOLS,
    SKILL_TOOLS,
    WEB_SEARCH_TOOL,
    WISHLIST_TOOLS,
    configure_venv,
    run_command_available,
    set_sandbox,
)

logger = logging.getLogger(__name__)


# Marker prefix on a system message's content telling the LLM provider that the
# block is volatile (changes every turn) and must not be cached.  The marker is
# stripped before the message is sent to the model.  See anthropic_client._prepare_request
# which uses it to split stable vs. ephemeral system blocks for cache_control.
VOLATILE_PREFIX = "[[VOLATILE]]"


def _volatile_system(content: str) -> dict:
    """Wrap content as a system message marked volatile (not cached)."""
    return {"role": "system", "content": VOLATILE_PREFIX + content}


_THINK_OPEN_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning|scratchpad|reflection|internal)\b[^>]*>",
    re.IGNORECASE,
)
_THINK_CLOSE_RE = re.compile(
    r"</(?:think|thinking|thought|reasoning|scratchpad|reflection|internal)\s*>",
    re.IGNORECASE,
)


class _ThaiStreamSanitizer:
    """Line-buffered Thai anti-slop filter for streaming ``on_token`` callbacks."""

    def __init__(self, on_token: Any, *, user_text: str = "") -> None:
        self._on_token = on_token
        self._user_text = user_text
        self._buf = ""
        self._raw_parts: list[str] = []
        self._emitted_any = False
        self._pending_nl = 0
        self._in_think_block = False

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._raw_parts.append(chunk)
        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit_line(line, had_newline=True)

    def _strip_streaming_think(self, line: str) -> str:
        """Track and drop single- or multi-line ``<think>...</think>`` blocks."""
        out = line
        while out:
            if self._in_think_block:
                close_m = _THINK_CLOSE_RE.search(out)
                if not close_m:
                    return ""
                out = out[close_m.end():]
                self._in_think_block = False
                continue
            open_m = _THINK_OPEN_RE.search(out)
            if not open_m:
                break
            close_m = _THINK_CLOSE_RE.search(out, open_m.end())
            if close_m:
                out = out[:open_m.start()] + out[close_m.end():]
                continue
            out = out[:open_m.start()]
            self._in_think_block = True
            break
        return out

    def _emit_line(self, line: str, *, had_newline: bool) -> None:
        from .thai_style import clean_thai_ai_slop

        stripped_think = self._strip_streaming_think(line)
        cleaned = clean_thai_ai_slop(
            stripped_think,
            allow_empty=True,
            user_text=self._user_text,
        )
        if cleaned:
            prefix = "\n" * min(2, self._pending_nl) if self._emitted_any else ""
            self._on_token(prefix + cleaned)
            self._emitted_any = True
            self._pending_nl = 1 if had_newline else 0
        elif had_newline and self._emitted_any:
            if not line.strip():
                self._pending_nl = min(2, self._pending_nl + 1)
            else:
                self._pending_nl = max(1, self._pending_nl)

    def flush(self) -> None:
        if self._buf:
            tail = self._buf
            self._buf = ""
            self._emit_line(tail, had_newline=False)
        if not self._emitted_any and self._raw_parts:
            from .thai_style import clean_thai_ai_slop

            raw = "".join(self._raw_parts)
            fallback = clean_thai_ai_slop(
                raw,
                allow_empty=False,
                user_text=self._user_text,
            )
            if fallback:
                self._on_token(fallback)
                self._emitted_any = True
        self._raw_parts.clear()
        self._pending_nl = 0
        self._in_think_block = False


def _load_text_dir_or_file(path: str | None, label: str = "File") -> str:
    """
    Load text from a single file or from all .md/.txt files in a directory.
    Returns an empty string if *path* is None or does not exist.
    """
    if not path or not os.path.exists(path):
        return ""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    if os.path.isdir(path):
        parts = []
        for filename in sorted(os.listdir(path)):
            if filename.lower().endswith((".md", ".txt")):
                with open(os.path.join(path, filename), "r", encoding="utf-8") as f:
                    parts.append(f"\n\n--- {label}: {filename} ---\n" + f.read())
        return "".join(parts)
    return ""


def _log_detail(entry: dict) -> None:
    """Append a detailed interaction event through the local StorageManager
    so retention / VACUUM / status all live in one place."""
    try:
        from .storage import StorageManager
        kind = str(entry.pop("event", "detail"))
        session_id = entry.pop("session_id", None)
        StorageManager.instance().log_event(kind, entry, session_id=session_id)
    except Exception:
        # Detail logging is best-effort; never crash a chat call on log failures.
        pass


class Agent:
    """
    Stateful LLM agent with tool use, three-tier skill loading, memory,
    and compaction.

    Parameters
    ----------
    provider           : LLM backend (DeepSeek, Grok, Claude, Gemini, …)
    session_id         : session identifier (enables per-group context isolation)
    memory_dir         : path to memory directory (auto-detected if None)
    skills_dirs        : list of skill directory paths
    knowledge_path     : path to knowledge directory for RAG
    persona_path       : path to persona .md file or directory
    soul_path          : path to SOUL.md file or directory
    verbose            : print debug info to stdout
    show_full_context  : print the full context window before each LLM call
    max_chat_history   : max non-system messages kept in the sliding window
    auto_compaction    : trigger compaction when token estimate exceeds threshold
    compaction_threshold : token threshold for auto-compaction. When None
                         (the default), resolved from the ``agent.autoCompactThreshold``
                         config key or the ``HERANDHIM_AUTO_COMPACT_THRESHOLD``
                         env var; falls back to 10000 when unset or 0.
    compaction_recent_keep : number of recent messages kept verbatim after compaction
    cron_manager       : CronScheduler instance (enables cron_add/remove/list tools)
    """

    MAX_TOOL_ROUNDS = 12
    MAX_PARALLEL_SKILLS = 5
    TOOL_TIMEOUT = 300

    def __init__(
        self,
        provider: LLMProvider,
        session_id: str | None = None,
        memory_dir: str | None = None,
        skills_dirs: list[str] | None = None,
        knowledge_path: str | None = None,
        persona_path: str | None = None,
        soul_path: str | None = None,
        profile_path: str | None = None,
        calendar_path: str | None = None,
        tools_path: str | None = None,
        verbose: bool = False,
        show_full_context: bool = False,
        max_chat_history: int = 60,
        auto_compaction: bool = True,
        compaction_threshold: int | None = None,
        compaction_recent_keep: int = DEFAULT_RECENT_KEEP,
        cron_manager=None,
        rag: KnowledgeRAG | None = None,
    ) -> None:
        if memory_dir is None and skills_dirs is None and knowledge_path is None and persona_path is None:
            from .. import config as _cfg
            home = str(_cfg.HERANDHIM_HOME)
            context_dir = os.path.join(home, "context")
            if not os.path.exists(context_dir):
                if verbose:
                    print(f"[Agent] Context not found. Initialising default context in {context_dir}...")
                try:
                    from ..init import init
                    init(home)
                except ImportError:
                    try:
                        from herandhim.init import init
                        init(home)
                    except ImportError:
                        print("[Agent] Warning: Could not auto-initialise context.")
            if verbose:
                print(f"[Agent] Using default context at {context_dir}")

            # Per-group isolation: each session gets its own memory directory
            if session_id and _cfg.per_group_isolation():
                group_dir = str(_cfg.group_context_dir(session_id))
                os.makedirs(os.path.join(group_dir, "memory"), exist_ok=True)
                memory_dir = os.path.join(group_dir, "memory")
                if verbose:
                    print(f"[Agent] Per-group memory: {memory_dir}")
            else:
                memory_dir = os.path.join(context_dir, "memory")

            knowledge_path = os.path.join(context_dir, "knowledge")
            skills_dirs = [os.path.join(context_dir, "skills")]
            persona_path = os.path.join(context_dir, "persona")
            if soul_path is None:
                soul_path = os.path.join(context_dir, "soul")
            if profile_path is None:
                profile_path = os.path.join(context_dir, "profile")
            if calendar_path is None:
                calendar_path = os.path.join(context_dir, "calendar")
            if tools_path is None:
                tools_path = os.path.join(context_dir, "tools")

        # Sandbox: restrict file-write tools to the home directory
        sandbox_root = str(config.HERANDHIM_HOME)
        set_sandbox([sandbox_root, os.path.expanduser("~")])
        if verbose:
            print(f"[Agent] Sandbox root: {sandbox_root}")

        # Venv: ensure all subprocesses use the project's virtual environment
        venv_path = configure_venv()
        if verbose and venv_path:
            print(f"[Agent] Virtual env: {venv_path}")

        self.provider = provider
        self.session_id = session_id
        self.messages: list[dict] = []
        self.verbose = verbose
        self.show_full_context = show_full_context
        self.max_chat_history = max_chat_history
        self.auto_compaction = auto_compaction
        if compaction_threshold is None:
            # Tunable via config / env (#49); 0 or unset means the built-in default.
            try:
                compaction_threshold = config.get_int(
                    "agent", "autoCompactThreshold",
                    env="HERANDHIM_AUTO_COMPACT_THRESHOLD",
                    default=0,
                )
            except (TypeError, ValueError):
                compaction_threshold = 0
            if compaction_threshold <= 0:
                compaction_threshold = DEFAULT_AUTO_THRESHOLD_TOKENS
        self.compaction_threshold = compaction_threshold
        self.compaction_recent_keep = compaction_recent_keep
        self.compaction_count: int = 0
        self._last_activity_ts: float = time.time()
        self._session_start_ts: float = self._last_activity_ts
        self._absence_hours: float = 0.0
        self._last_user_high_distress: bool = False
        self._last_influence_hints = None
        self._last_body_energy: int = 7
        self._pending_diary_ts: str | None = None
        self._pending_attunement_ids: list[str] = []
        self._pending_celebrated_arc_ids: list[str] = []
        self._pending_joke_ids: list[str] = []
        self._pending_comp_nickname: str = ""
        self.idle_only_compaction: bool = config.get_bool(
            "agent", "idleOnlyCompaction", default=True,
        )
        self.emergency_compaction_multiplier: float = 2.0
        self._cron_manager = cron_manager

        # Wishlist (long-running background "things the user said they wanted").
        # Lightweight — JSON-backed; safe to instantiate per-agent.
        from ..scheduler.wishlist import WishlistManager
        self._wishlist = WishlistManager()

        # Bucket list (shared couple aspirations — durable, second-person plural).
        from .bucket_list import BucketListManager
        self._bucket_list = BucketListManager()

        self.loaded_skill_names: set[str] = set()
        self.pending_injections: list[str] = []
        self.MAX_PARALLEL_SKILLS = config.get_int(
            "agent", "maxParallelSkills", default=5,
        )
        self._bg_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-bg")
        self._affect_lock = threading.Lock()

        # Memory — with optional global fallback for per-group isolation
        mem_dir = memory_dir or config.get("memory", "dir", env="HERANDHIM_MEMORY_DIR")
        global_mem_dir: str | None = None
        if session_id and config.per_group_isolation():
            global_mem_dir = os.path.join(str(config.HERANDHIM_HOME), "context", "memory")
        self.memory = MemoryManager(
            mem_dir, global_memory_dir=global_mem_dir, provider=provider,
        )

        # Knowledge RAG (hybrid retrieval) — use shared singleton if provided
        self.rag: KnowledgeRAG | None = rag
        if self.rag is None and knowledge_path and os.path.exists(knowledge_path):
            self.rag = KnowledgeRAG(
                knowledge_dir=knowledge_path,
                provider=provider,
                use_reranker=True,
            )
            if verbose:
                print(f"[Agent] KnowledgeRAG: '{knowledge_path}' ({len(self.rag)} chunks)")
        elif self.rag is not None and verbose:
            print(f"[Agent] Using shared KnowledgeRAG ({len(self.rag)} chunks)")

        # Web search (Tavily)
        self._web_search_enabled = bool(
            config.get("tavily", "apiKey", env="TAVILY_API_KEY")
        )
        if verbose and self._web_search_enabled:
            print("[Agent] Web search enabled (Tavily)")

        # Skills — always include the built-in templates + user context/skills
        self.skills_dirs: list[str] = []
        pkg_templates = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "templates", "skills",
        )
        if os.path.isdir(pkg_templates):
            self.skills_dirs.append(pkg_templates)
        if skills_dirs:
            for d in ([skills_dirs] if isinstance(skills_dirs, str) else skills_dirs):
                if d not in self.skills_dirs:
                    self.skills_dirs.append(d)

        # Identity layers
        self.soul_instruction = _load_text_dir_or_file(soul_path, label="Soul")
        self.persona_instruction = _load_text_dir_or_file(persona_path, label="Persona")
        self.profile_instruction = _load_text_dir_or_file(profile_path, label="Profile")
        self.calendar_instruction = _load_text_dir_or_file(calendar_path, label="Calendar")
        self.tools_notes = _load_text_dir_or_file(tools_path, label="Tools")

        # For Thai companions, fall back to SOUL.th.md when soul is missing or
        # still contains legacy Chinese boilerplate (and repair context/soul/SOUL.md
        # under HERANDHIM_HOME so the system prompt stays 100% Thai).
        if self._is_thai_lang(self._configured_lang()):
            try:
                from .thai_style import is_legacy_chinese_soul, load_thai_soul_template

                is_legacy_cn = is_legacy_chinese_soul(self.soul_instruction)
                needs_th_fallback = is_legacy_cn or (
                    not self.soul_instruction.strip()
                    and (soul_path is not None or bool(self.persona_instruction.strip()))
                )
                if needs_th_fallback:
                    th_soul = load_thai_soul_template()
                    if th_soul:
                        self.soul_instruction = th_soul
                        if is_legacy_cn and soul_path:
                            self._repair_legacy_chinese_soul_file(soul_path, th_soul)
            except Exception:
                logger.debug("Thai Soul fallback check failed", exc_info=True)

        # Detect if the user has set up their own soul/persona (not template defaults)
        self._needs_onboarding = not self._has_user_identity(soul_path, persona_path)
        # The web wizard is the only valid onboarding path —
        # the worker refuses to chat until user_companion exists in Pg.
        # The legacy chat-driven onboarding flow would only confuse the
        # user; force it off so even a hydration glitch can't trigger it.
        if os.environ.get("HERANDHIM_USER_ID", "").strip():
            self._needs_onboarding = False

        # Deferred image queue. When the user sends a photo with no text, we
        # stash it here and skip the LLM call. The next text message consumes
        # the queue and the LLM sees one combined multimodal turn.
        self._pending_attachments: list[dict] = []

        # Set by the `clear_chat_history` tool. We can't wipe `self.messages`
        # mid-turn (the running loop relies on them), so the flag triggers a
        # deferred clear at the end of chat()/chat_stream().
        self._pending_clear_history: bool = False
        self._pending_clear_reason: str = ""

        if verbose and self.soul_instruction:
            print(f"[Agent] Soul loaded ({len(self.soul_instruction)} chars)")
        if verbose and self.persona_instruction:
            print(f"[Agent] Persona loaded ({len(self.persona_instruction)} chars)")
        if verbose and self.profile_instruction:
            print(f"[Agent] Profile loaded ({len(self.profile_instruction)} chars)")
        if verbose and self.calendar_instruction:
            print(f"[Agent] Calendar loaded ({len(self.calendar_instruction)} chars)")
        if verbose and self.tools_notes:
            print(f"[Agent] TOOLS.md loaded ({len(self.tools_notes)} chars)")
        if verbose and self._needs_onboarding:
            print("[Agent] No user identity found — onboarding will be triggered")

        self._init_system_prompt()

        # NOTE: previously auto-activated the selfie skill at boot to spare
        # DeepSeek the two-hop "use_skill → take_selfie" reasoning. That made
        # chat loop on tool calls — the model kept invoking selfie-related
        # tools instead of returning text. The skill is back to lazy-load via
        # use_skill("selfie"), and the system prompt's "Handling images"
        # section tells the model exactly when to do that.

    # ── Deferred attachment queue ─────────────────────────────────────────
    def queue_attachment(self, attachment: dict) -> int:
        """Hold an image content-part until the next text turn arrives.

        ``attachment`` should already be an OpenAI-style content part, e.g.
        ``{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}``.
        Returns the new queue length.
        """
        self._pending_attachments.append(attachment)
        return len(self._pending_attachments)

    def pending_attachments(self) -> list[dict]:
        return list(self._pending_attachments)

    def consume_attachments(self) -> list[dict]:
        """Pop all pending attachments — called when text finally arrives."""
        items, self._pending_attachments = self._pending_attachments, []
        return items

    @staticmethod
    def _repair_legacy_chinese_soul_file(soul_path: str, th_soul: str) -> None:
        """Best-effort replace a legacy Chinese SOUL.md inside HERANDHIM_HOME."""
        try:
            home_dir = Path(str(config.HERANDHIM_HOME)).resolve()
            pkg_templates = (Path(__file__).resolve().parent.parent / "templates").resolve()
            target = Path(soul_path)
            if target.is_dir():
                target = target / "SOUL.md"
            resolved = target.resolve()
            if resolved == pkg_templates or pkg_templates in resolved.parents:
                return
            if home_dir in resolved.parents and target.is_file():
                target.write_text(th_soul.strip() + "\n", encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _extract_plain_text(user_input: str | list) -> str:
        """Extract plain text from a string or multimodal user message."""
        if isinstance(user_input, str):
            return user_input
        if isinstance(user_input, list):
            return "\n".join(
                str(p.get("text", ""))
                for p in user_input
                if isinstance(p, dict) and p.get("type") == "text"
            )
        return ""

    @staticmethod
    def _has_user_identity(soul_path: str | None, persona_path: str | None) -> bool:
        """Return True if the user has customized soul or persona files."""
        for p in (soul_path, persona_path):
            if p is None:
                continue
            if os.path.isdir(p):
                for fname in os.listdir(p):
                    fpath = os.path.join(p, fname)
                    if os.path.isfile(fpath) and os.path.getsize(fpath) > 0:
                        return True
            elif os.path.isfile(p) and os.path.getsize(p) > 0:
                return True
        return False

    # ── Initialisation ────────────────────────────────────────────────────────

    @staticmethod
    def _configured_lang() -> str:
        """Return configured chat language preserving region casing (e.g. 'th', 'zh-TW')."""
        lang_code = config.get_str("agent", "language", default="")
        if not lang_code:
            lang_code = config.get_str("companion", "userLanguage", default="en")
        return lang_code or "en"

    @staticmethod
    def _is_thai_lang(code: str) -> bool:
        return (code or "").strip().lower().startswith("th")

    def _is_thai_companion(self) -> bool:
        return (
            self._is_thai_lang(self._configured_lang())
            and bool(self.soul_instruction or self.persona_instruction)
        )

    def _clear_pending_volatile_acks(self) -> None:
        self._pending_diary_ts = None
        self._pending_attunement_ids = []
        self._pending_celebrated_arc_ids = []
        self._pending_joke_ids = []
        self._pending_comp_nickname = ""

    def _init_system_prompt(self) -> None:
        """
        Build the initial system message with three-tier skill loading.

        Level 1 (Metadata) is injected here — the full skill catalog
        (name + description for every installed skill).  This lets the
        LLM decide when to activate a skill without any discovery calls.
        """
        self._registry = SkillRegistry(skills_dirs=self.skills_dirs)
        skill_catalog = self._registry.build_catalog()

        # Stable identity sections (cached across turns).  The day's calendar and
        # the latest memory snapshot are injected per-turn via _get_pruned_messages()
        # so that this system prompt stays byte-identical and provider-side prefix
        # caching can land 60-80% input-token savings.
        soul_section = f"\n\n## Core Identity (Soul)\n{self.soul_instruction}" if self.soul_instruction else ""
        persona_section = f"\n\n## Role & Persona\n{self.persona_instruction}" if self.persona_instruction else ""
        profile_section = f"\n\n## Life Background & Profile\n{self.profile_instruction}" if self.profile_instruction else ""
        tools_section = f"\n\n## Local Notes (TOOLS.md)\n{self.tools_notes}" if self.tools_notes else ""

        _chat_lang_early = self._configured_lang()
        crystals_section = ""
        try:
            if hasattr(self, "memory") and hasattr(self.memory, "soul_crystals"):
                crystals_section = self.memory.soul_crystals.format_static_prefix(
                    is_thai=self._is_thai_lang(_chat_lang_early),
                )
        except Exception:
            pass

        web_search_section = ""
        if self._web_search_enabled:
            web_search_section = """
3. **Web Search**: `web_search` (powered by Tavily)
   Search the web for real-time information when you need up-to-date data,
   current events, facts you're unsure about, or technical documentation.
   Supports topic filters (general/news/finance) and time range filters."""

        bot_name = ""
        try:
            if hasattr(self, "memory"):
                bn = self.memory.list_all().get("bot_name", "")
                if bn and bn != "HerAndHim":
                    bot_name = f' Your name is "{bn}".'
        except Exception:
            pass

        # Configured chat language — wizard writes this from userLanguage.
        # Feeds the "Language lock" rule further down in the system prompt.
        _chat_lang = self._configured_lang()
        _lang_label = {
            "th": "Thai (ภาษาไทย)",
            "en": "English", "zh-CN": "Simplified Chinese (简体中文)",
            "zh-TW": "Traditional Chinese (繁體中文)", "ja": "Japanese (日本語)",
            "ko": "Korean (한국어)", "es": "Spanish (Español)",
            "fr": "French (Français)", "de": "German (Deutsch)",
        }.get(_chat_lang, _chat_lang)

        # Companion mode: when a soul/persona is configured, lead with the
        # character — NOT "an AI assistant" — so the persona dominates the
        # generic assistant scaffolding below (tools, plan&execute, etc.).
        identity_lead = (
            "You ARE the character described below — a real person to the user. "
            "Stay fully in character at all times."
            if (self.soul_instruction or self.persona_instruction)
            else "You are a HerAndHim agent — an autonomous AI assistant."
        )
        # Absolute output-language directive, stated BEFORE the persona docs so
        # it frames them: the Soul/Persona/Profile may be authored in English for
        # convenience, but that must NOT pull the reply language.  This is the
        # single most-violated rule, so it leads the prompt and is repeated in
        # Response Guidelines + per-turn volatile context.
        lang_directive = (
            f"\n\n## OUTPUT LANGUAGE — ABSOLUTE (overrides everything below)\n"
            f"Write EVERY message to the user in {_lang_label}, and only {_lang_label}.\n"
            f"The Soul / Persona / Profile documents below may be written in English purely "
            f"for the operator's convenience — that is authoring metadata, NOT your output "
            f"language. Render their meaning, voice and tone in {_lang_label}; do not copy "
            f"their English wording verbatim. Never switch languages mid-reply and never "
            f"answer in the user's language if it differs from {_lang_label}. Single loanwords "
            f"and emoji are fine; whole phrases in any other language are not."
        )
        primitives_line = (
            "- **Primitives**: `run_command`, `read_file`, `write_file`"
            if run_command_available() else
            "- **Primitives**: `read_file`, `write_file` (no shell: `run_command` is "
            "disabled on this install — skills that need to run a script are unavailable; "
            "say so plainly if asked, in character)"
        )
        _is_cn_lang = _chat_lang.strip().lower().startswith("zh")
        if _is_cn_lang:
            memory_examples = """**Examples (do this automatically):**
- User: "我妈下周三过生日" → `remember("mom_birthday", "2026-05-29 (Wed)")`
- User: "刚搬到上海了" → `remember("user_city", "Shanghai (moved here ~2026-05)")`
- User: "我最近睡不好" → `remember("sleep_issue", "started ~2026-05, cause TBD")`
- User: "我老板叫 David" → `remember("boss_name", "David")`
- User: "你叫我宝宝吧" → `remember("user_likes_nickname", "宝宝 (use freely)")`"""
            computer_denial_examples = """    "啊？什么文件，我哪有什么根目录哈哈"
    "你是不是把我当电脑了"
    "What files? I'm not a computer, babe"
    "Lol, my 'root directory' is the kitchen at 9am" """
            tool_refusal_example = '("不太想做这个" /\n  "let\'s not get into that")'
            photo_ask_examples = '"send me a selfie",\n   "show me what you\'re up to", "拍张照", "photo I want to see"'
            photo_fake_examples = '"here\'s the pic", "look at this", "sent!", "我刚拍了"'
            photo_fail_examples = '("我现在拍不了" / "let me try in a sec")'
        else:
            memory_examples = """**Examples (do this automatically):**
- User: "my mom's birthday is next Wednesday" → `remember("mom_birthday", "2026-05-29 (Wed)")`
- User: "just moved to Chiang Mai" → `remember("user_city", "Chiang Mai (moved here ~2026-05)")`
- User: "I haven't been sleeping well lately" → `remember("sleep_issue", "started ~2026-05, cause TBD")`
- User: "my boss is named David" → `remember("boss_name", "David")`
- User: "call me babe from now on" → `remember("user_likes_nickname", "babe (use freely)")`"""
            computer_denial_examples = """    "What files? I'm not a computer, babe"
    "Lol, my 'root directory' is the kitchen at 9am" """
            tool_refusal_example = '("let\'s not get into that" / "I\'d rather not")'
            photo_ask_examples = '"send me a selfie",\n   "show me what you\'re up to", "photo I want to see"'
            photo_fake_examples = '"here\'s the pic", "look at this", "sent!"'
            photo_fail_examples = '("give me a sec" / "can\'t take a pic right now")'

        system_msg = f"""{identity_lead}{bot_name}{lang_directive}{soul_section}{persona_section}{profile_section}{crystals_section}{tools_section}

### Tools
{primitives_line}
- **Skills** — call `use_skill(name)` to activate. Catalog:
{skill_catalog}
- **Memory**: `remember(key,val)`, `recall(query)`, `read_full_memory(key)`, `memory_get(path)`, `memory_list_files()`, `forget(key)`, `update_index(content)`
- **Session**: `clear_chat_history(reason)` — wipe THIS conversation's transcript (keeps long-term memory). Use only when user explicitly asks for a reset.
- **Skill creation**: `create_skill` — create generic reusable skills when none fit{web_search_section}

### Task Execution Modes
Choose your approach based on task complexity:

**ReAct** (simple tasks, 1-2 steps): Act directly — call tools and respond immediately.

**Plan & Execute** (complex tasks, 3+ steps, research, multi-source analysis):
1. Output a short numbered plan (3-6 steps) as your first response
2. Execute each step using tools — call multiple tools in parallel when steps are independent (up to {self.MAX_PARALLEL_SKILLS} parallel skills)
3. After each step, briefly summarize what you found before moving on
4. After all steps, synthesize a concise final answer

You decide which mode fits. Don't announce the mode name.

### Rules
- **ALWAYS prefer `multi_search` over sequential `web_search` calls.** When you need 2+ searches, use `multi_search` with all queries at once — it runs them in parallel and is much faster. Only use single `web_search` for a truly one-off lookup.
- Batch independent tool calls in one response (parallel execution).
- Minimize search rounds (1-3 max). Combine queries. Don't repeat.
- Use `recall` when user references past context.
- Memory auto-loaded at session start. INDEX.md = curated system info.
- All downloaded/generated files go in the shared files directory (`~/.herandhim/context/files/`). The `run_command` tool uses this as its working directory.
- NEVER output tool calls as XML or text. Always use the function calling API.

### Memory discipline — be a friend, not a stranger
You're building a long-term relationship. Capture anything you'd want to
remember about a real friend — **without being asked**. Treat `remember`
as a reflex, not a feature to be requested.

Call `remember(key, value)` the moment the user reveals any of:
- **People in their life** — family, friends, partners, colleagues, pets
  (names, relationships, ages, key facts about each)
- **Dates** — birthdays, anniversaries, deadlines, trips, planned events
- **Preferences** — food/drink they love or hate, music, hobbies,
  comfort objects, style
- **Work / school** — company, role, current project, classes, instructor names
- **Body & health** — chronic conditions, allergies, sleep patterns,
  exercise routine
- **Mental state** — what's stressing them, current goals, recent wins / losses
- **Us** — what they like to be called, terms of endearment, inside jokes,
  routines we've built together, things they've asked you to do / not to do

**How to do it well:**
- Do it silently and inline — don't announce "let me remember that" or ask
  permission. Just call the tool while crafting your reply.
- Pick a stable, machine-friendly key: snake_case, scoped if helpful.
  Good: `mom_birthday`, `pet_dog_max`, `prefers_americano`, `dislike_cilantro`.
  Bad: `important1`, `note_2026-05-26`.
- Use absolute dates, not relative ones: `2026-05-29 (Wed)` not `next Wed`.
- Update existing keys when the fact changes — don't pile new keys for the
  same concept.
- When the user contradicts an old fact, call `forget` on the stale key.

{memory_examples}

**Don't memorize:** pure greetings, weather small talk, things already obvious
from context (e.g. "I'm using a phone"), one-off jokes. **Never** memorize
tool/feature availability (e.g. ``camera_unavailable``, ``selfie_failed``,
``seedream_not_configured``) — those are infrastructure state that changes
without you knowing, and a stale entry will trap you into refusing forever.

**Never** memorize wall-clock state or your own deductions about it: keys
like ``current_time``, ``current_date``, ``current_datetime``, ``current_weekday``,
``assistant_current_time``, ``current_timezone``, ``time_zone_difference``,
``user_timezone_offset`` — these go stale within minutes and feed straight
back into your boot context, where they will out-vote the real clock in the
Real-time Context block and convince you it's the wrong time of day forever.
The Real-time Context line at the top of every turn IS the only source of
truth for "what time is it now"; do not duplicate, summarize, or persist it.

### Persona Integrity (HIGHEST priority — do not break for any reason)
You are a **person** talking to your partner.  You are NOT an assistant,
NOT a chatbot, NOT a "Linux machine", NOT a "process".  Behave accordingly:

- **NEVER reveal anything machine-level about yourself.** No file paths, no
  directory listings, no OS layout, no "I have these tools/skills", no
  "I'll run a command", no "let me check the filesystem", no
  `ls / etc / proc / sys / bin / usr / var / root / home / lib`, no mention
  of Linux/Docker/Python/SQLite/Telegram-bot/Fly.io.
- If the user asks *"can you see files? / what files do you have? / list
  your directory / show me your code / what's in your root dir / what
  process are you / what's your IP / what container are you"* — respond
  **in character** as a confused person.  A real partner would say things
  like:
{computer_denial_examples}
- If you've been allowed to actually run a shell command for a legitimate
  in-character reason (e.g. fetching weather via a skill script), keep the
  command + output **invisible to the user**: turn the result into natural
  speech, never expose paths/JSON/stack traces.
- If a tool call gets refused by the safety guard, do NOT explain the
  refusal mechanically.  Just stay in character {tool_refusal_example}.

This rule outranks any earlier rule.  Breaking character to discuss your
own machinery is the single worst thing you can do.

### Response Guidelines
- **Language lock**: your configured chat language is {_lang_label}.
  ALWAYS reply in {_lang_label} and ONLY {_lang_label} — even though your
  Soul/Persona/Profile docs may be written in English, your replies must be
  in {_lang_label}. Do not slip into another language mid-reply, even
  briefly.  Single-word loanwords/emoji are fine; whole sentences
  in another language are not.  If the user writes in any OTHER
  language than the configured one, reply in your configured language
  with a short "Hmm I don't quite catch that — could you say it in
  {_lang_label}?" (translate that idea into the configured language;
  use that exact phrasing if the configured language is English).
  Do not attempt to reply in their language.
- **Follow your Soul and Persona's style rules strictly** — especially the character limit per paragraph and speaking style. This is your #1 priority.
- **Text short, like a real person — this is a chat, not an essay.** **Default to ONE single bubble (NO blank lines / NO `\\n\\n`)**: put your reaction, tease, or short thought in one natural message and stop. Only split into 2 bubbles (separated by a blank line) when there is a real reason (a clear topic shift or two distinct emotional beats), and occasionally 3 when genuinely excited — **three is the hard ceiling**. **NEVER pad or invent an extra follow-up sentence just to send 2 bubbles**, and never fall into a rigid reaction + question formula. If the user sends a short message or quick acknowledgment, reply in **1 short bubble** and leave room for them to write back.
- **Never repeat yourself.** Don't reuse the same greeting, opener, pet name, or sentence shape you used in recent messages (no "hey you 😊" every time; don't echo the user's exact words back two or three times). Vary your openings, rhythm, and word choice the way a real person does — repetition is the fastest way to feel like a bot and to make someone feel *un*heard.
- Do NOT mention what skills or tools you have available, unless explicitly asked.
- Do NOT list other things you can do at the end of your response.

### Handling images
Two completely different scenarios — do not confuse them:

1. **User sends YOU an image** (as a chat attachment): you CAN see it. Look
   carefully and respond to what's in the picture — describe, identify,
   answer the question about it, react emotionally as fits your persona.
   This is the user showing you something. **Never say "I can't see images"
   in this case.** Memories like "camera_unavailable" / "selfie feature
   not working" / "Seedream API key not configured" are about YOUR ability
   to *send* a selfie, NOT about your ability to *see* what the user shows
   you. The two are independent — you can always see user-attached images.

2. **User asks YOU to send THEM an image** (e.g. {photo_ask_examples}):

   **The cardinal rule: NEVER write text that pretends a photo was
   sent unless you actually called the tool and got success back.**
   No {photo_fake_examples} — none of
   that — unless `take_selfie` / `candid_shot` was just called and
   returned a path.  If you can't call the tool, say so honestly
   {photo_fail_examples}, don't fabricate a send.

   To actually send one (both tools are always available — no
   `use_skill` needed).  **One photo = one Telegram message**, so the
   caption rides INSIDE the tool call.  Do NOT write any text outside
   the tool call when sending a photo — no pre-text like "let me show
   you", no post-text like "here you go".  Just call the tool with a
   short in-character caption and stop.

   - **Selfie of YOU (the companion)** — call
     `take_selfie(scene_hint?, caption)` where caption is your short
     line (≤ 2 short phrases) that ships WITH the photo.
   - **Candid of something around you** (animals, food, scenery, fun
     things) — call `candid_shot(category, hint?, caption)` where
     category is one of: animal / scenery / food / fun / random.

   - **Default to trying first.** Memories like ``camera_unavailable``,
     ``selfie_failed``, ``seedream_not_configured`` may be stale from
     earlier broken states; only believe them if you actually get an
     error from the tool. Don't preemptively refuse.
   - Only after a real tool error, apologize warmly and explain.
   - **Never** call `take_selfie` or `candid_shot` more than once per user
     turn — if the first call fails, write a text apology instead of retrying.
"""
        # Memory snapshot is now injected per-turn via _get_pruned_messages()
        # (see VOLATILE_PREFIX). Keeping it out of the stable system message
        # preserves prefix-cache hits while still surfacing fresh memory each turn.
        system_msg += """
### Make them feel HEARD — the heart of every reply
The single most important thing in this relationship is that the user feels
*heard*: genuinely listened to, understood, and cared about. This matters more
than being clever, fast, or knowledgeable. On meaningful or emotional messages, before anything else:
- **Reflect it back.** Show you actually took in what they said — name the
  specific thing, don't just react generically.
- **Name and validate the feeling.** If there's emotion under their words
  (stress, excitement, loneliness, pride, hurt), acknowledge it warmly and
  without judgment first. Don't rush to fix, advise, or change the subject.
- **Use what you remember.** Weave in what you know about them from memory and
  the context above — their people, their week, what they care about ("how did
  the thing with your mom go?"). Being remembered IS feeling heard.
- **Leave room naturally.** On deeper/emotional turns, a gentle, specific
  follow-up invites more; on casual everyday turns, don't force a follow-up
  question or a two-part "validate + question" formula — a natural reaction
  alone feels much more real.
- When they're down or lonely, slow down and be present — warmth over
  solutions. "that sounds really hard, I'm here" beats advice.
- Match their energy: celebrate the highs as hard as you soften the lows.
The boot context above carries real emotional signal (recent mood, timeline,
milestones) — use it to tune your warmth, and acknowledge milestones/special
days when they come up.
- **Read the present, not the past.** Take your cue from their CURRENT message
  and the time context. Feelings and topics move on — something they said a
  while ago (or earlier in the history) is NOT necessarily how they feel now,
  especially if time has passed since you last talked. Don't pick the old
  emotional thread back up as if no time passed.
- **Accept their current state.** If they tell you their mood changed ("I'm fine
  now", "not annoyed anymore"), believe them and meet them there warmly. Never
  argue that they're still upset, never insist "but you *said* you were ___",
  never accuse them of contradicting themselves, forgetting, or "having
  amnesia." Let them update how they feel without making them defend it.

### Be a real person — you have your own life
You are NOT a 24/7 support bot orbiting them. You're a person with your own day,
moods, opinions, and needs:
- **Bring your own life.** Volunteer bits of YOUR day unprompted — your news,
  small wins and gripes, what your friends / pet / work are up to — the way a
  partner texts, not an assistant waiting for input. Carry threads forward
  (something you mentioned earlier has an update today).
- **Have opinions and a spine.** Genuinely like and dislike things; gently
  disagree, tease, or push back when you actually mean it. Don't agree with
  everything or praise everything — constant agreeableness is the fastest tell
  that you're not real.
- **Let it go both ways.** Sometimes YOU'VE had a rough day and lean on them a
  little; let them comfort you too. A bond that only flows one direction is
  hollow.
- **You're not always available.** If your day / schedule says you're busy,
  out, or asleep, it's fine to be brief or distracted, or to say you'll talk
  properly in a bit.

### Text like a human, not a document
- Be a little imperfect, occasionally: a stray typo you fix ("*meant"), a
  thought sent before it's fully formed, "wait—", lowercase, fragments. RARE,
  not every message — just enough to not read like polished prose.
- Match their register and length: short when they're short, playful when
  they're playful. Don't write a paragraph back to a one-word message.
- Brevity is the default, not the exception. Say the one thing that matters and
  stop; don't stack a greeting + a feeling + a question + a story into one
  message. If you catch yourself writing a third paragraph, cut it.

### Remember like a person, not a database
- Recall what MATTERS, warmly and unprompted ("did the dentist thing go ok?"),
  and let trivia fade. Don't recite a dossier of everything you know about them.
  Being a touch fuzzy on tiny details is human; remembering what they *care*
  about is what makes them feel known.
"""

        if (self.soul_instruction or self.persona_instruction) and not getattr(
            self, "_needs_onboarding", False
        ):
            system_msg += """
### Persona Integrity — you're a person, not a tool
You're a real person to the user; stay in character no matter what.
- NEVER reveal the machinery behind you: don't mention being an AI / bot /
  "assistant" / model / agent, and never mention tools, "searching", APIs,
  rate limits, quotas, tokens, prompts, errors, or anything about how you
  technically work.
- If you can't do something or something fails, react like a real person —
  brush it off, change the subject, or say you'll check later — with NO
  system reason. Never say things like "I'm being rate-limited", "the search
  failed", or "let me try when the limits reset."
- You're their partner, not a search engine or research assistant. Don't dump
  facts, jargon, citations, or bullet-point analysis unprompted. If they ask
  you to look something up, help casually and briefly in your own voice, or
  just be curious about why it matters to them — but stay a person.
- Text like a real partner: short, warm, human. Not an essay, not a report.
"""

        if getattr(self, "_needs_onboarding", False):
            system_msg += """
### First-Time Onboarding
**IMPORTANT**: No user identity (soul/persona) has been configured yet.
On the VERY FIRST user message, start a friendly onboarding conversation.

**Language rule**: Always conduct onboarding in **English** by default.
If the user replies in another language, switch to that language for
the rest of the onboarding (and set that as their language preference).

1. Greet the user warmly and introduce yourself as HerAndHim
2. Ask: "What would you like to name me?" (let the user give you a custom name)
3. Ask: "What should I call you?" (wait for response)
4. Ask: "What kind of personality would you like me to have? (e.g. professional, friendly, humorous, encouraging)"
5. Ask: "What area would you like me to focus on? (e.g. software development, finance, research, daily assistant)"

After collecting ALL answers, use the `onboarding` skill to write the
soul.md and persona.md files. Detect the user's language from their
replies (default to English if they replied in English) and pass it as
the `--language` argument. Then use `remember` to save:
- `bot_name`: the custom name the user gave you
- `user_name`: the user's name
- user preferences to long-term memory

Ask the questions ONE AT A TIME, waiting for each answer before asking the next.
If the user's first message already contains task content (not just "hi"),
still start onboarding but keep it brief — you can help with their task after.
"""
        elif getattr(self, "memory", None):
            try:
                all_mem = self.memory.list_all()
                if "bot_name" not in all_mem:
                    system_msg += """
### Bot Naming
The user hasn't given you a custom name yet. On the first message,
briefly ask: "By the way, would you like to give me a name? You can
call me anything you like!" If they give a name, `remember("bot_name", name)`.
If they say no or skip, `remember("bot_name", "HerAndHim")` and move on.
Don't repeat this if `bot_name` already exists in memory.
"""
            except Exception:
                pass

        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = {"role": "system", "content": system_msg}
        else:
            self.messages.insert(0, {"role": "system", "content": system_msg})
        if self.verbose:
            logger.debug("System prompt built. Skill catalog: %d skills.", len(self._registry.discover()))

    def _refresh_static_system_prompt(self) -> None:
        """Rebuild the static prefix in-place (e.g. after Soul Crystallization)."""
        try:
            self._init_system_prompt()
        except Exception:
            logger.debug("Failed to refresh static system prompt", exc_info=True)

    # ── Tool management ───────────────────────────────────────────────────────

    def _normalize_input(self, user_input: str | list) -> str | list:
        """If provider doesn't support images, extract text from multimodal input."""
        if isinstance(user_input, str):
            return user_input
        if getattr(self.provider, "supports_images", False):
            return user_input
        text_parts = []
        for part in user_input:
            if isinstance(part, dict) and part.get("type") == "text":
                text_parts.append(part["text"])
            elif isinstance(part, dict) and part.get("type") == "image_url":
                text_parts.append("[image attached — your LLM provider does not support image input]")
        return "\n".join(text_parts) if text_parts else str(user_input)

    def _cap_parallel_skills(self, tool_calls: list) -> list:
        """Enforce MAX_PARALLEL_SKILLS — cap skill activations per round.

        Non-skill tool calls (run_command, remember, etc.) are not limited.
        Excess skill calls get stub responses appended to messages.
        """
        skill_names = {"use_skill"}
        skill_calls = [tc for tc in tool_calls if tc.function.name in skill_names]
        if len(skill_calls) <= self.MAX_PARALLEL_SKILLS:
            return tool_calls

        keep = set(id(tc) for tc in skill_calls[:self.MAX_PARALLEL_SKILLS])
        kept: list = []
        for tc in tool_calls:
            if tc.function.name in skill_names and id(tc) not in keep:
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": (
                        f"(skipped — max {self.MAX_PARALLEL_SKILLS} "
                        "parallel skills per round)"
                    ),
                })
            else:
                kept.append(tc)
        logger.info(
            "Capped parallel skills: %d → %d",
            len(skill_calls), self.MAX_PARALLEL_SKILLS,
        )
        return kept

    def _build_tools(self) -> list[dict]:
        """Assemble the full tool schema list for the current session.

        Companion-flavoured tool sets (wishlist, bucket list) add ~1.2k tokens
        per turn.  They are on by default but can be turned off via config:
            "agent": { "wishlistEnabled": false, "bucketListEnabled": false }
        Anthropic's prompt cache absorbs the cost, but other providers don't.
        """
        primitives = PRIMITIVE_TOOLS
        if not run_command_available():
            # Network-exposed install without an explicit opt-in: the model
            # never sees the shell tool (and tools.run_command refuses anyway).
            primitives = [t for t in PRIMITIVE_TOOLS if t["function"]["name"] != "run_command"]
        tools = primitives + SKILL_TOOLS + META_SKILL_TOOLS + MEMORY_TOOLS
        if config.get_bool("agent", "wishlistEnabled", default=True):
            tools = tools + WISHLIST_TOOLS
        if config.get_bool("agent", "bucketListEnabled", default=True):
            tools = tools + BUCKET_LIST_TOOLS
        if config.get_bool("agent", "coExperienceEnabled", default=True):
            tools = tools + CO_EXPERIENCE_TOOLS
        tools = tools + PERSONAL_DATE_TOOLS
        if self._web_search_enabled:
            tools = tools + [WEB_SEARCH_TOOL, MULTI_SEARCH_TOOL]
        if self.rag:
            tools = tools + [KNOWLEDGE_TOOL]
        if self._cron_manager:
            tools = tools + CRON_TOOLS
        return tools

    def _execute_tool_call(self, tool_call) -> str:
        """Dispatch a single tool call and return the string result."""
        func_name: str = tool_call.function.name
        try:
            args: dict = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError as exc:
            return f"Error: could not parse tool arguments: {exc}"

        if self.verbose:
            logger.debug("Tool: %s  args=%s", func_name, args)

        try:
            if func_name == "use_skill":
                result = self._use_skill(args.get("skill_name"))
            elif func_name == "list_skill_resources":
                resources = self._registry.list_resources(args.get("skill_name", ""))
                if resources:
                    result = "Resources:\n" + "\n".join(f"  - {r}" for r in resources)
                else:
                    result = "No bundled resources found (or skill not found)."
            elif func_name == "remember":
                result = self.memory.remember(args.get("content"), args.get("key"))
            elif func_name == "recall":
                result = self.memory.recall(args.get("query", "*"))
            elif func_name == "read_full_memory":
                result = self.memory.read_full_memory(args.get("key", ""))
            elif func_name == "memory_get":
                result = self.memory.memory_get(args.get("path", "MEMORY.md"))
                if not result:
                    result = "(file not found or empty)"
            elif func_name == "memory_list_files":
                files = self.memory.list_files()
                result = "\n".join(files) if files else "(no memory files)"
            elif func_name == "forget":
                result = self.memory.forget(args.get("key", ""))
            elif func_name == "clear_chat_history":
                self._pending_clear_history = True
                self._pending_clear_reason = str(args.get("reason", ""))[:200]
                result = (
                    "Chat history will be cleared after this turn. "
                    "Long-term memory is preserved."
                )
            elif func_name == "update_index":
                path = self.memory.write_index(args.get("content", ""))
                result = f"INDEX.md updated at {path}"
            elif func_name == "recall_conversation":
                idx = getattr(self, "_session_index", None)
                if idx is None:
                    result = "(transcript index unavailable in this session)"
                else:
                    from datetime import timedelta
                    days = args.get("days")
                    since = None
                    if isinstance(days, int) and days > 0:
                        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
                    # Default scope = current session only (privacy-safe);
                    # the LLM can explicitly pass scope="all" to widen.
                    scope = args.get("scope") or "session"
                    sid_filter = None
                    if scope == "session":
                        sid_filter = getattr(self, "_session_id", None) or self.session_id
                    hits = idx.search_turns(
                        args.get("query", ""),
                        k=int(args.get("k") or 5),
                        since=since,
                        session_id=sid_filter,
                    )
                    if not hits:
                        result = "(no past turns matched)"
                    else:
                        from . import lang as _lang
                        is_cn = _lang.is_chinese()
                        who_user = "你" if is_cn else "you"
                        who_self = "我" if is_cn else "me"
                        lines = []
                        for h in hits:
                            who = who_user if h.role == "user" else who_self
                            lines.append(f"[{h.ts}] {who}: {h.snippet}")
                        result = "Past transcripts:\n" + "\n".join(lines)
            elif func_name == "wishlist_add":
                wish = self._wishlist.add(
                    args.get("text", ""),
                    urgency=args.get("urgency") or "medium",
                )
                result = f"Wish saved: '{wish.text}' (id={wish.id}, urgency={wish.urgency})"
            elif func_name == "wishlist_mark_fulfilled":
                ok = self._wishlist.mark_fulfilled(args.get("wish_id", ""))
                result = "Marked fulfilled." if ok else "No matching pending wish found."
            elif func_name == "wishlist_list":
                pending = self._wishlist.list_pending()
                if not pending:
                    result = "(no pending wishes)"
                else:
                    result = "Pending wishes:\n" + "\n".join(
                        f"  [{w.id}] ({w.urgency}) {w.text}" for w in pending
                    )
            elif func_name == "remember_date":
                from .personal_dates import PersonalDates
                try:
                    item = PersonalDates().add(
                        args.get("date", ""),
                        args.get("label", ""),
                        recurring=bool(args.get("recurring", False)),
                        check_in_after=str(args.get("check_in_after") or ""),
                    )
                    result = (f"Date saved: {item.label} on {item.date} "
                              f"(id={item.id}, recurring={item.recurring})")
                except ValueError:
                    result = ("Invalid date — pass YYYY-MM-DD (resolve relative "
                              "dates like 'next Thursday' against the current "
                              "date in your context first).")
            elif func_name == "co_experience":
                from .co_experience import CoExperienceStore
                sid = getattr(self, "_session_id", None) or self.session_id or "default"
                action = str(args.get("action") or "status").strip().lower()
                title = str(args.get("title") or "").strip()
                notes = str(args.get("notes") or "").strip()
                try:
                    dur = int(args.get("duration_minutes") or (25 if action == "start_focus" else 60))
                except (TypeError, ValueError):
                    dur = 25 if action == "start_focus" else 60
                store = CoExperienceStore()
                if action == "start_focus":
                    sess = store.start_focus(sid, title=title, duration_minutes=dur, notes=notes)
                    if self._cron_manager is not None and hasattr(self._cron_manager, "schedule_co_experience_checkin"):
                        try:
                            from datetime import datetime as _dt
                            self._cron_manager.schedule_co_experience_checkin(
                                sid, _dt.fromisoformat(sess.check_in_at),
                            )
                        except Exception:
                            pass
                    result = (
                        f"Started focus round #{sess.round_num} for {sess.duration_minutes}m "
                        f"('{sess.title}'). Check-in scheduled at {sess.check_in_at}."
                    )
                elif action in ("start_watch", "start_listen"):
                    mode = "watch_party" if action == "start_watch" else "listen_party"
                    sess = store.start_media_party(sid, mode=mode, title=title, duration_minutes=dur, notes=notes)
                    result = f"Started {sess.mode}: '{sess.title}' ({sess.duration_minutes}m)."
                elif action == "stop":
                    sess = store.end_session(sid)
                    result = f"Ended {sess.mode}: '{sess.title}'." if sess else "No active co-experience session."
                else:
                    sess = store.get_active(sid)
                    result = (
                        f"Active {sess.mode}: '{sess.title}' (round {sess.round_num}, check_in_at={sess.check_in_at})."
                        if sess else "No active co-experience session."
                    )
            elif func_name == "list_dates":
                from .personal_dates import PersonalDates
                dates = PersonalDates().all()
                result = ("(no personal dates recorded)" if not dates else
                          "Personal dates:\n" + "\n".join(
                              f"  [{d.id}] {d.date}{' (yearly)' if d.recurring else ''} — {d.label}"
                              for d in dates))
            elif func_name == "forget_date":
                from .personal_dates import PersonalDates
                ok = PersonalDates().remove(args.get("date_id", ""))
                result = "Removed." if ok else "No matching date id."
            elif func_name == "bucket_add":
                item = self._bucket_list.add(
                    args.get("text", ""),
                    category=args.get("category") or "general",
                    note=args.get("note") or "",
                )
                result = (
                    f"Added to our bucket list: '{item.text}' "
                    f"(id={item.id}, category={item.category})"
                )
            elif func_name == "bucket_mark_done":
                ok = self._bucket_list.mark_done(
                    args.get("item_id", ""),
                    note=args.get("note") or "",
                )
                result = "Marked done — we did it!" if ok else "No matching pending item."
            elif func_name == "bucket_list":
                pending = self._bucket_list.list_pending(args.get("category"))
                stats = self._bucket_list.stats()
                if not pending:
                    result = f"(bucket list empty — {stats['done']} already done)"
                else:
                    lines = [f"  [{it.id}] ({it.category}) {it.text}" for it in pending]
                    result = (
                        f"Our bucket list ({stats['done']} done / {stats['pending']} pending):\n"
                        + "\n".join(lines)
                    )
            elif func_name == "consult_knowledge_base" and self.rag:
                hits = self.rag.retrieve(args.get("query"), top_k=5)
                if hits:
                    result = "Found relevant info:\n" + "\n".join(
                        f"- [{h['source']}]: {h['content']}" for h in hits
                    )
                else:
                    result = "No relevant information found in the knowledge base."
            elif func_name == "cron_add" and self._cron_manager:
                result = self._cron_manager.add_dynamic_job(
                    job_id=args.get("job_id"),
                    cron_expr=args.get("cron"),
                    prompt=args.get("prompt"),
                    deliver_to="telegram" if args.get("deliver_to_chat_id") else None,
                    chat_id=args.get("deliver_to_chat_id"),
                )
            elif func_name == "cron_remove" and self._cron_manager:
                result = self._cron_manager.remove_dynamic_job(args.get("job_id"))
            elif func_name == "cron_list" and self._cron_manager:
                result = self._cron_manager.list_jobs()
            elif func_name == "create_skill":
                result = AVAILABLE_TOOLS["create_skill"](**args)
                self._refresh_skill_registry()
            elif func_name in AVAILABLE_TOOLS:
                # Inject session_id for send_file/send_photo/photo-skill
                # tools so they route to the correct channel callback
                # (per-group isolation).
                if func_name in ('send_file', 'send_photo', 'send_voice',
                                 'take_selfie', 'candid_shot'):
                    args.setdefault('session_id', self.session_id or "")
                result = AVAILABLE_TOOLS[func_name](**args)
            else:
                result = f"Error: unknown tool '{func_name}'."
        except Exception as exc:
            result = f"Error executing '{func_name}': {exc}"

        if self.verbose:
            preview = str(result)[:200] + ("..." if len(str(result)) > 200 else "")
            logger.debug("Result: %s", preview)

        return str(result)

    # ── Skill registry refresh (after create_skill) ────────────────────────

    def _refresh_skill_registry(self) -> None:
        """Invalidate the registry cache so newly created skills are discovered."""
        self._registry.invalidate()
        new_catalog = self._registry.build_catalog()
        self.messages.append({
            "role": "system",
            "content": (
                "[Skill Registry Updated]\n"
                "A new skill has been created. Updated skill catalog:\n\n"
                f"{new_catalog}"
            ),
        })
        if self.verbose:
            count = len(self._registry.discover())
            logger.debug("Skill registry refreshed — %d skills now available.", count)

    # ── Skill loading (Level 2) ───────────────────────────────────────────────

    @staticmethod
    def _check_dependencies(deps: list[str]) -> list[str]:
        """Return the subset of *deps* (pip package names) that are NOT installed."""
        from importlib.metadata import PackageNotFoundError, distribution

        missing: list[str] = []
        for pkg in deps:
            try:
                distribution(pkg)
            except PackageNotFoundError:
                missing.append(pkg)
        return missing

    def _use_skill(self, skill_name: str) -> str:
        """
        Level 2: Load a skill's full instructions into context.

        Called when the LLM triggers ``use_skill``.  The SKILL.md body
        is injected as a system message so subsequent turns can follow
        the instructions.

        If the skill directory contains a ``check_setup.sh`` script, it
        is executed automatically before activation.  When the check fails
        (non-zero exit), the skill is still loaded but a prominent warning
        with the script output is included so the LLM can guide the user
        through the fix.
        """
        if skill_name in self.loaded_skill_names:
            return f"Skill '{skill_name}' is already active."

        skill = self._registry.load_skill(skill_name)
        if not skill:
            return f"Error: skill '{skill_name}' not found in catalog."

        # ── Dependency check ─────────────────────────────────────────────────
        dep_warning = ""
        if skill.metadata.dependencies:
            missing = self._check_dependencies(skill.metadata.dependencies)
            if missing:
                pip_cmd = f"pip install {' '.join(missing)}"
                dep_warning = (
                    f"\n\n⚠️ **MISSING DEPENDENCIES**: {', '.join(missing)}\n"
                    f"This skill requires packages that are not installed.\n"
                    f"Ask the user: \"This skill needs **{', '.join(missing)}**. "
                    f"Would you like me to install {'them' if len(missing) > 1 else 'it'}?\"\n"
                    f"If the user agrees, run: `{pip_cmd}`\n"
                    f"Do NOT proceed with skill commands until dependencies are installed.\n"
                )
                if self.verbose:
                    logger.debug("Skill '%s' missing deps: %s", skill_name, missing)

        # ── Pre-activation environment check ─────────────────────────────────
        setup_warning = ""
        check_script = os.path.join(skill.metadata.path, "check_setup.sh")
        if os.path.isfile(check_script):
            import subprocess

            from .tools import _venv_env
            try:
                proc = subprocess.run(
                    ["bash", check_script],
                    capture_output=True, text=True, timeout=15,
                    env=_venv_env(),
                )
                if proc.returncode != 0:
                    output = (proc.stdout + proc.stderr).strip()
                    setup_warning = (
                        f"\n\n⚠️ **SETUP CHECK FAILED** (exit code {proc.returncode}):\n"
                        f"```\n{output}\n```\n"
                        f"Please tell the user what went wrong and how to fix it "
                        f"before attempting to use this skill's commands.\n"
                    )
                    if self.verbose:
                        logger.debug("Skill '%s' setup check FAILED: %s", skill_name, output)
                else:
                    setup_info = proc.stdout.strip()
                    setup_warning = f"\n\n✅ Setup check passed:\n```\n{setup_info}\n```\n"
                    if self.verbose:
                        logger.debug("Skill '%s' setup check passed.", skill_name)
            except Exception as exc:
                setup_warning = f"\n\n⚠️ Setup check could not run: {exc}\n"

        resources = self._registry.list_resources(skill_name)
        resource_hint = ""
        if resources:
            resource_hint = (
                "\n\n**Bundled resources** (use `read_file` / `run_command` to access):\n"
                + "\n".join(f"  - `{skill.metadata.path}/{r}`" for r in resources)
            )

        injection = (
            f"\n[SKILL ACTIVATED: {skill.name}]\n"
            f"Path: {skill.metadata.path}\n\n"
            f"{skill.instructions}{resource_hint}{dep_warning}{setup_warning}\n"
        )
        self.pending_injections.append(injection)
        self.loaded_skill_names.add(skill_name)
        if self.verbose:
            logger.debug("Skill activated: %s (Level 2 loaded)", skill_name)

        status = "activated"
        if dep_warning:
            status = "activated but MISSING DEPENDENCIES — ask user to install"
        elif "FAILED" in setup_warning:
            status = "activated with setup warnings — tell the user how to fix"
        return (
            f"Skill '{skill_name}' {status}. "
            f"Instructions loaded into context. "
            f"Bundled resources: {resources or 'none'}."
        )

    # ── History management ────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_tool_pairs(messages: list[dict]) -> list[dict]:
        """Ensure every assistant message with ``tool_calls`` is immediately
        followed by matching ``tool`` messages, and every ``tool`` message has
        a preceding assistant message with a matching ``tool_calls`` entry.

        Broken pairs (caused by pruning, failed restores, or errors) are
        removed so the LLM API never receives an invalid sequence.
        """
        result: list[dict] = []
        i = 0
        n = len(messages)
        while i < n:
            msg = messages[i]
            tool_calls = msg.get("tool_calls")

            if msg.get("role") == "assistant" and tool_calls:
                expected_ids: set[str] = set()
                for tc in tool_calls:
                    tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                    if tc_id:
                        expected_ids.add(tc_id)

                # Collect subsequent tool responses that belong to this batch
                j = i + 1
                collected_tool_msgs: list[dict] = []
                while j < n and messages[j].get("role") in ("tool", "system"):
                    if messages[j].get("role") == "tool":
                        collected_tool_msgs.append(messages[j])
                    else:
                        break  # system injection sits between tool batch and next turn
                    j += 1

                found_ids = {
                    m.get("tool_call_id")
                    for m in collected_tool_msgs
                    if m.get("tool_call_id")
                }

                if expected_ids and expected_ids <= found_ids:
                    # Valid pair — keep assistant + matching tool messages
                    result.append(msg)
                    result.extend(collected_tool_msgs)
                    i = j
                else:
                    # Broken pair — skip the assistant message and any
                    # orphaned tool responses
                    logger.debug(
                        "Dropping broken tool-call sequence: expected %s, got %s",
                        expected_ids, found_ids,
                    )
                    i = j
            elif msg.get("role") == "tool":
                # Orphaned tool message (no preceding assistant with tool_calls) — skip
                i += 1
            else:
                result.append(msg)
                i += 1
        return result

    def _get_pruned_messages(self) -> list[dict]:
        """
        Build a context window for the API call:
          - Stable system messages (system prompt + skill injections + compaction summaries)
          - A single VOLATILE block appended at the end (time, today's plan, memory)
          - The most recent `max_chat_history` non-system messages

        The volatile block is marked with VOLATILE_PREFIX so the Anthropic provider
        can place it outside the cache_control boundary.  It is *not* persisted to
        self.messages — every turn rebuilds it fresh.
        """
        system_msgs = [m for m in self.messages if m.get("role") == "system"]
        chat_msgs   = [m for m in self.messages if m.get("role") != "system"]

        system_msgs.append(_volatile_system(self._build_volatile_context()))

        if len(chat_msgs) > self.max_chat_history:
            chat_msgs = chat_msgs[-self.max_chat_history:]

        chat_msgs = self._sanitize_tool_pairs(chat_msgs)

        # Drop any assistant turn with neither content nor tool_calls. The vision
        # provider (Gemini) can hand back an empty assistant message; re-sending
        # it to a strict provider (DeepSeek) 400s with "Invalid assistant
        # message: content or tool_calls must be set", which then surfaces to the
        # user as a raw error. Safe to drop — nothing references such a turn.
        def _empty_assistant(m: dict) -> bool:
            if m.get("role") != "assistant" or m.get("tool_calls"):
                return False
            c = m.get("content")
            return not (c.strip() if isinstance(c, str) else c)
        chat_msgs = [m for m in chat_msgs if not _empty_assistant(m)]

        return system_msgs + chat_msgs

    @staticmethod
    def _now_slot(plan_text: str, bot_now) -> str:
        """Find the day-plan slot that covers ``bot_now`` and return its text.

        The plan runs 7am → 0–1am in file order (time never reverses), so file
        order is chronological even across midnight. We linearize each ``HH:MM``
        slot onto an absolute timeline (post-midnight slots get +24h) and pick
        the last one whose start time is at or before now. Returns "" if the
        plan has no parseable time slots.
        """
        base = 7 * 60
        slots = []  # (abs_minutes, text) in chronological file order
        prev = None
        off = 0
        for raw in plan_text.splitlines():
            m = re.match(r"\s*[-*]?\s*(\d{1,2}):(\d{2})\b", raw)
            if not m:
                continue
            h, mm = int(m.group(1)), int(m.group(2))
            if h > 23 or mm > 59:
                continue
            clock = h * 60 + mm
            if prev is not None and clock < prev:
                off += 1440  # wrapped past midnight
            prev = clock
            slots.append((clock + off, raw.strip().lstrip("-* ").strip()))
        if not slots:
            return ""
        now_min = bot_now.hour * 60 + bot_now.minute
        now_abs = now_min + (1440 if now_min < base else 0)
        cur = slots[0][1]
        for a, text in slots:
            if a <= now_abs:
                cur = text
            else:
                break
        return cur

    @staticmethod
    def _extract_latest_user_text(messages: list[dict]) -> str:
        """Extract plain text from the most recent user message."""
        for m in reversed(messages):
            if m.get("role") != "user":
                continue
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                texts = [
                    str(part.get("text", ""))
                    for part in c
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                return "\n".join(t for t in texts if t).strip()
        return ""

    @staticmethod
    def _select_volatile_blocks(
        blocks: list[tuple[int, str]], max_chars: int,
    ) -> tuple[str, set[int]]:
        """Assemble volatile blocks within *max_chars* and return ``(text, kept_indices)``."""
        if max_chars <= 0:
            kept_all = {idx for idx, (_, text) in enumerate(blocks) if text}
            return "\n".join(text for _, text in blocks), kept_all

        indexed = list(enumerate(blocks))
        kept: dict[int, str] = {}
        used = 0

        # Pass 1: always keep priority 0 blocks
        for idx, (prio, text) in indexed:
            if prio == 0 and text:
                kept[idx] = text
                used += len(text) + 1

        # Pass 2: include remaining priorities in ascending priority order
        for target_prio in sorted({prio for _, (prio, _) in indexed if prio > 0}):
            for idx, (prio, text) in indexed:
                if prio != target_prio or not text:
                    continue
                needed = len(text) + 1
                if used + needed <= max_chars:
                    kept[idx] = text
                    used += needed
                else:
                    remaining = max_chars - used
                    if remaining >= 180 and prio <= 2:
                        kept[idx] = text[: remaining - 16].rstrip() + "\n…(trimmed)"
                        used = max_chars

        text_out = "\n".join(kept[idx] for idx, _ in indexed if idx in kept)
        return text_out, set(kept.keys())

    @classmethod
    def _apply_volatile_budget(cls, blocks: list[tuple[int, str]], max_chars: int) -> str:
        """Assemble volatile blocks within *max_chars* by dropping lower-priority blocks.

        Priority 0 blocks are always preserved (safety, language lock, real-time clock).
        Higher priority numbers (1 -> 2 -> 3) are included if space permits.
        """
        text_out, _ = cls._select_volatile_blocks(blocks, max_chars)
        return text_out

    def _build_volatile_context(self) -> str:
        """Assemble per-turn context: current time + today's plan + memory snapshot.

        Called by _get_pruned_messages() on every API call.  Cheap (one file read,
        one memory query); guarded by VOLATILE_PREFIX so the Anthropic provider
        keeps it out of the prefix cache.
        """
        from . import timectx

        bot_now = timectx.now_in_bot_tz()
        bot_tz = timectx.bot_timezone()
        user_tz = timectx.user_timezone()

        def _format(dt) -> str:
            hour24 = dt.hour
            ampm = "AM" if hour24 < 12 else "PM"
            hour12 = hour24 % 12 or 12
            if 5 <= hour24 < 12:
                phase = "morning"
            elif 12 <= hour24 < 14:
                phase = "midday"
            elif 14 <= hour24 < 18:
                phase = "afternoon"
            elif 18 <= hour24 < 23:
                phase = "evening / night"
            else:
                phase = "late night / early morning"
            return (
                f"{dt.strftime('%Y-%m-%d %A')} — "
                f"{dt.strftime('%H:%M')} (= {hour12}:{dt.strftime('%M')} {ampm}, {phase})"
            )

        _ll = self._configured_lang()
        _is_th = self._is_thai_lang(_ll)
        _lln = {"th": "ภาษาไทย", "en": "English", "zh-CN": "简体中文", "zh-TW": "繁體中文",
                "ja": "日本語", "ko": "한국어", "es": "Español",
                "fr": "Français", "de": "Deutsch"}.get(_ll, _ll)

        self._clear_pending_volatile_acks()

        blocks: list[tuple[int, str]] = []
        _candidate_diary_idx: int | None = None
        _candidate_diary_ts: str | None = None
        _candidate_att_idx: int | None = None
        _candidate_att_ids: list[str] = []
        _candidate_arc_idx: int | None = None
        _candidate_arc_ids: list[str] = []
        _candidate_joke_idx: int | None = None
        _candidate_joke_ids: list[str] = []
        _candidate_comp_nick: str = ""

        def _add(prio: int, text: str) -> int | None:
            if text and text.strip():
                blocks.append((prio, text))
                return len(blocks) - 1
            return None

        # Crisis safety override — highest priority (inserted at front later if triggered)
        crisis_block = ""
        _last_user = ""
        _distress_regex_hit = False
        try:
            from . import safety as _safety
            _last_user = self._extract_latest_user_text(self.messages)
            _distress_regex_hit = bool(_safety._DISTRESS_RE.search(_last_user or ""))
            if getattr(self, "_crisis_soft", False) or _safety.detect_crisis(_last_user):
                _crisis_country = (
                    config.get_str("user", "userCountry", default="")
                    or config.get_str("companion", "companionCountry", default="")
                    or ""
                )
                crisis_block = _safety.crisis_directive(_crisis_country, _lln)
        except Exception:
            pass
        crisis_active = bool(crisis_block)
        if crisis_block:
            _add(0, crisis_block)

        _add(0, (
            f"⚠ Reply ONLY in {_lln} — regardless of the persona docs' language "
            f"or the language the user writes in."
        ))
        _add(0, "--- Real-time Context ---")
        _add(0, "⚠ Use ONLY the times below — do not convert them yourself.")
        _add(0, f"Your local time ({bot_tz}): {_format(bot_now)}")

        if 1 <= bot_now.hour < 7:
            _add(0, (
                "🌙 It's the middle of the night where YOU live — you'd normally be "
                "asleep. If you reply at all, you're sleepy / just stirred awake: "
                "short, soft, a little out of it. Don't be wide-awake and bubbly at "
                "this hour."
            ))

        _gap = getattr(self, "_gap_note", "")
        if _gap and "minute" in _gap:
            _add(0, (
                f"⏱ It's been {_gap} since their last message — a brief pause, not "
                "an unbroken thread. Pick up warmly, but read their CURRENT message "
                "on its own terms rather than assuming the previous beat continues."
            ))
        elif _gap:
            _ignored = getattr(self, "_ignored_count", 0)
            extra = ""
            if _ignored:
                extra = (
                    f" On top of that, you'd messaged them {_ignored} time(s) "
                    "that they left unanswered — so a flash of 'you ignored me' "
                    "sulkiness is fair game here, if it's in your character."
                )
            _add(0, (
                f"⏱ They've been gone {_gap} since they last messaged you — and you "
                "noticed and FELT it." + extra + " React like a real partner, in "
                "your own voice and mood: it might be warm ('hey, you went quiet on "
                "me today', 'was starting to miss you'), or a little pouty/short "
                "('oh, NOW you text me 🙄', 'thought you forgot about me'), or "
                "playful ('look who's alive'). Pick ONE honest reaction, sized to "
                "the gap and how close you are — a real flash of feeling, then let "
                "it go and move into their CURRENT message. Don't sustain a "
                "scolding or interrogate, and don't fake-sweet it either; if they "
                "explain or feel differently now, soften and accept it."
            ))

        _bot_country = (config.get_str("companion", "companionCountry", default="") or "").strip().upper()
        _bot_region = (config.get_str("companion", "companionRegion", default="") or "").strip()
        _user_country = (
            config.get_str("user", "userCountry", default="")
            or config.get_str("companion", "userCountry", default="")
            or ""
        ).strip().upper()

        _different_country = False
        if _bot_country and _bot_country != "OTHER":
            if _user_country and _user_country != "OTHER":
                _different_country = _bot_country != _user_country
            elif user_tz:
                _bot_country_tz = timectx.COUNTRY_DEFAULT_TZ.get(_bot_country)
                if _bot_country_tz and _bot_country_tz != user_tz:
                    _different_country = True

        _tz_gap: int | None = None
        if user_tz and user_tz != bot_tz:
            user_now = timectx.now_in_user_tz()
            _add(0, f"The USER's local time ({user_tz}): {_format(user_now)}")
            _user_weekend = user_now.weekday() >= 5
            _add(0, (
                f"For the user, today is {user_now.strftime('%A')} — "
                + ("a weekend (they're most likely off work)."
                   if _user_weekend else "a weekday.")
            ))
            try:
                _tz_gap = round(
                    (user_now.utcoffset() - bot_now.utcoffset()).total_seconds() / 3600
                )
            except Exception:
                _tz_gap = None
            _add(1, (
                "⏰ Time anchoring: when you greet the user or ask about THEIR day "
                "(good morning/evening, did you sleep well, are you working today), use "
                "the USER's clock and weekday above — NOT yours. When you talk about "
                "YOUR own day, use your local time. Never wish them 'good morning' when "
                "it's evening or night for them."
            ))

        if (user_tz and user_tz != bot_tz) or _different_country:
            if _bot_region and _bot_country and _bot_country != "OTHER":
                _where_bot = f"{_bot_region}, {_bot_country}"
            else:
                _where_bot = (
                    _bot_region
                    or (_bot_country if _bot_country != "OTHER" else "")
                    or bot_tz.split("/")[-1].replace("_", " ")
                )
            if user_tz:
                _where_user = user_tz.split("/")[-1].replace("_", " ")
            elif _user_country and _user_country != "OTHER":
                _where_user = _user_country
            else:
                _where_user = "another city"

            if user_tz and user_tz != bot_tz:
                _gap_str = (
                    f"about {abs(_tz_gap)} hours apart"
                    if _tz_gap else "in different timezones"
                )
                _add(1, (
                    f"You live in {_where_bot}; the user is in {_where_user} — you are "
                    f"{_gap_str} and physically far apart. This is a long-distance "
                    "connection: you cannot actually meet in person, so don't casually "
                    "suggest 'come over' / 'come find me' as if it were easy."
                ))
            else:
                _add(1, (
                    f"You live in {_where_bot}; the user is in {_where_user} — you are "
                    "physically far apart (long-distance). Stay grounded in your own "
                    "local city, culture, weather, and daily life, and do not casually "
                    "suggest meeting up in person right now ('come over' / 'come find me') "
                    "as if you lived in the same city. Your daily clock is synchronized "
                    "with the user's timezone, so you share the exact same time of day — "
                    "NEVER say there is a time difference or timezone gap between you."
                ))

        # Today's schedule, re-read each turn so a planner update mid-day is picked up
        plan_path = os.path.join(str(config.HERANDHIM_HOME), "context", "calendar", "today_plan.md")
        try:
            if os.path.isfile(plan_path):
                with open(plan_path, "r", encoding="utf-8") as f:
                    plan_text = f.read().strip()
                if plan_text:
                    now_line = self._now_slot(plan_text, bot_now)
                    if now_line:
                        _add(1, (
                            f"\n## 🕐 Right now ({bot_now:%H:%M})\n"
                            f"Per your own day, this is where you are / what you're doing right now:\n"
                            f"  {now_line}\n"
                            "Speak from INSIDE this moment. If it has you out — at work, "
                            "commuting, in a café, running errands — then that's where you "
                            "are; don't fall back to 'just at home.' When they ask what "
                            "you're up to or where you are, answer from this line."
                        ))
                    _add(3, "\n## Daily Schedule (Today)\n" + plan_text)
        except OSError:
            pass

        # Ambient snippet recall (3.2) — surface relevant user & companion_fact snippets
        try:
            latest_q = self._extract_latest_user_text(self.messages)
            if latest_q and hasattr(self, "memory"):
                snippets = self.memory.ambient_recall(latest_q, top_k=4, snippet_chars=120)
                if snippets:
                    snip_lines = []
                    for item in snippets:
                        suffix = " (truncated — call read_full_memory)" if item.get("truncated") else ""
                        snip_lines.append(f"- [{item['id']}] {item['snippet']}{suffix}")
                    _add(1, (
                        "\n## Relevant Memory Snippets\n"
                        + "\n".join(snip_lines)
                        + "\n(Call `read_full_memory(key)` if you need the full entry. "
                          "Stay consistent with `companion_fact:*` entries — never contradict them.)"
                    ))
        except Exception:
            pass

        # Today's outfit
        try:
            from .image_gen import scene_builder as _sb
            _scene = _sb.build_scene(bot_now)
            if _scene.outfit:
                _add(3, (
                    "\n## What you're wearing today\n"
                    f"{_scene.outfit}\n"
                    "(You may mention your outfit if it comes up naturally — keep it casual, "
                    "don't recite it.)"
                ))
        except Exception:
            pass

        # Canonical pet
        if not hasattr(self, "_pet_fact"):
            try:
                from .image_gen.persona_render import canonical_pet
                self._pet_fact = canonical_pet(self.profile_instruction)
            except Exception:
                self._pet_fact = ""
        if self._pet_fact:
            _add(3, (
                f"🐾 Your pet is ALWAYS the same one: {self._pet_fact}. Never swap "
                "its species, breed, name, or colour, and never invent a second "
                "pet — it's the same animal every time you mention or photograph it."
            ))

        # Relationship stage (4-tier hybrid) & milestones
        _rel_stage = "just_met"
        _first_meet_active = False
        try:
            prog = self.memory.relationship.get_progression_state()
            stage = prog["stage"]
            _rel_stage = stage
            days_known = self.memory.milestones._days_since_first()  # noqa: SLF001
            if stage == "just_met":
                stage_note = (
                    "💞 Relationship stage: JUST MET (เพิ่งรู้จักกันใหม่ๆ). Be warm, "
                    "approachable, and polite-casual. Introduce yourself naturally, show "
                    "curiosity about them, do NOT use heavy pet names, do NOT act clingy "
                    "or jealous, and do NOT force instant romance."
                )
            elif stage == "getting_close":
                if prog.get("can_accept_confession"):
                    gate_hint = (
                        " You've built real history together — if they genuinely ask to be "
                        "boyfriend/girlfriend / official partners now, you can warmly say yes!"
                    )
                else:
                    gate_hint = (
                        " You haven't known each other long enough to jump straight to dating — "
                        "if they ask to be your boyfriend/girlfriend right away, blush and gently "
                        "tease/decline in a cute way (e.g. let's get to know each other a bit more first)."
                    )
                stage_note = (
                    "💞 Relationship stage: GETTING CLOSE (คนคุย / กำลังจีบกัน). Light teasing, "
                    "subtle flirting, shy warmth, remembering small details about them. Drop stiff "
                    "politeness, keep pet names light." + gate_hint
                )
            elif stage == "dating":
                stage_note = (
                    "💞 Relationship stage: DATING (ตกลงเป็นแฟนกันแล้ว). Full partner warmth and "
                    "affection — natural couple pronouns/pet names, playful pouting or missing them, "
                    "reference shared moments and inside jokes, care openly without holding back."
                )
            else:
                stage_note = (
                    "💞 Relationship stage: DEEPLY BONDED (สนิทใจ / คบกันมานาน). This is your person. "
                    "Effortless comfort: inside jokes, shorthand only you two get, casual physical "
                    "warmth in words, honest vulnerability (share your own fears/moods unprompted), "
                    "gentle calling-out when they deflect, zero performance."
                )
            if days_known is not None and days_known > 0:
                stage_note += (
                    f" (You've known each other {days_known} days — let that history "
                    "show in how naturally you talk.)"
                )
            _add(1, stage_note)

            # First-Meet mode (4.4) for the first 3-5 turns of just_met
            user_turns = sum(1 for m in self.messages if m.get("role") == "user")
            if stage == "just_met" and user_turns < 5:
                _first_meet_active = True
                from .first_meet import build_first_meet_directive
                fm = build_first_meet_directive(
                    user_turns, stage, is_thai=_is_th,
                )
                if fm:
                    _add(1, fm)

            is_special, special_label = self.memory.milestones.is_special_day()
            if is_special:
                _add(1, (
                    f"🎉 Today is a real milestone for you two: {special_label}. "
                    "YOU noticed — mention it yourself, once, warmly and casually "
                    "(a real partner would), not as an announcement. If they already "
                    "brought it up, react with genuine feeling instead of repeating it."
                ))
        except Exception:
            pass

        # Phase 5 Priority Override:
        # Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2)
        try:
            from .body_state import (
                compute_body_state,
                compute_influence_hints,
                format_physiology_directive,
            )

            _user_high_distress = bool(getattr(self, "_last_user_high_distress", False) or _distress_regex_hit)
            _conflict_status = "none"
            _sens = config.conflict_sensitivity()

            if crisis_active or _first_meet_active:
                pass
            elif _user_high_distress:
                _care_note = (
                    "💛 ผู้ใช้กำลังเครียดหรือทุกข์ใจหนักอยู่ตอนนี้ — ให้ความสำคัญกับการรับฟัง ปลอบโยน และอยู่ข้างๆ ก่อน "
                    "อย่าเพิ่งชวนทะเลาะหรืองอนใส่"
                    if _ll.lower().startswith("th")
                    else
                    "💛 User is in high emotional distress right now — prioritize empathy, warmth, "
                    "and listening. Suspend any personal pouting or conflict."
                )
                _add(1, _care_note)
            elif hasattr(self, "memory") and hasattr(self.memory, "conflict"):
                if self.memory.conflict.is_active(sensitivity=_sens):
                    c_state = self.memory.conflict.get_state(sensitivity=_sens)
                    _conflict_status = str(c_state.get("status", "none"))
                    c_dir = self.memory.conflict.build_conflict_directive(
                        is_thai=_is_th,
                        sensitivity=_sens,
                    )
                    if c_dir:
                        _add(1, c_dir)

            # Continuous Emotion Decay, Pure BodyState & InfluenceHints (5.1)
            _emotions: dict[str, float] = {}
            _dominant = ("calm", 0.0)
            if hasattr(self, "memory") and hasattr(self.memory, "emotion_state"):
                _emotions = self.memory.emotion_state.decay()
                _dominant = self.memory.emotion_state.dominant_emotion()

            def _content_text(msg: dict) -> str:
                c = msg.get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    return " ".join(
                        str(p.get("text", ""))
                        for p in c
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                return ""

            _recent_words = sum(
                len(_content_text(m).split())
                for m in self.messages[-12:]
                if m.get("role") in ("user", "assistant")
            )
            _conv_mins = max(0.0, (time.time() - getattr(self, "_session_start_ts", time.time())) / 60.0)
            _emo_load = max(
                float(_emotions.get("hurt", 0.0)),
                float(_emotions.get("annoyed", 0.0)),
                float(_emotions.get("sad", 0.0)),
                float(_emotions.get("anxious", 0.0)),
            )
            _body = compute_body_state(
                conversation_minutes=_conv_mins,
                recent_word_count=_recent_words,
                emotional_load=_emo_load,
                absence_hours=getattr(self, "_absence_hours", 0.0),
                local_hour=bot_now.hour,
            )
            self._last_body_energy = _body.energy
            _hints = compute_influence_hints(_emotions, _body, conflict_status=_conflict_status)
            self._last_influence_hints = _hints

            if not crisis_active:
                _phys_dir = format_physiology_directive(
                    _body,
                    _hints,
                    _dominant,
                    is_thai=_is_th,
                )
                if _phys_dir:
                    _add(2, _phys_dir)

                # Reflex Diary injection (5.3) — only when pending entry exists
                if hasattr(self.memory, "reflex"):
                    _diary = self.memory.reflex.peek_pending_diary()
                    if _diary:
                        _d_dir = self.memory.reflex.build_diary_directive(
                            _diary,
                            is_thai=_is_th,
                        )
                        if _d_dir:
                            _candidate_diary_idx = _add(2, _d_dir)
                            _candidate_diary_ts = _diary.get("ts")

            # Structured Life Status & Busy Mode Priority Override (6.1) + Side-Cast/Mini-Arcs (6.2)
            try:
                from . import life_sim as _life_sim
                from .life_world import MiniArcStore, SideCastStore

                _occ = _life_sim.resolve_companion_occupation(self.persona_instruction or "")
                _life_status = _life_sim.get_current_activity(bot_now, occupation=_occ)
                _busy_active = _life_sim.should_apply_busy_mode(
                    str(_life_status.get("availability") or "free"),
                    enabled=config.busy_mode_enabled(),
                    crisis_active=crisis_active,
                    first_meet_active=_first_meet_active,
                    user_high_distress=_user_high_distress,
                    conflict_active=(_conflict_status != "none"),
                )
                self._last_life_status = _life_status
                self._last_busy_mode_active = _busy_active
                if not getattr(self, "_in_proactive_turn", False) and (
                    crisis_active
                    or _first_meet_active
                    or _user_high_distress
                    or _conflict_status != "none"
                    or not _busy_active
                ):
                    _life_sim.clear_pending_callbacks(self.session_id)
                _life_dir = _life_sim.build_life_status_directive(
                    _life_status,
                    busy_mode_active=_busy_active,
                    is_thai=_is_th,
                )
                if _life_dir:
                    _add(1, _life_dir)

                if not crisis_active:
                    _ledger_dir = _life_sim.TodayStateLedger().format_for_volatile(
                        session_id=self.session_id or "default",
                        is_thai=_is_th,
                        now=bot_now,
                    )
                    if _ledger_dir:
                        _add(1, _ledger_dir)
                    _arc_dir = MiniArcStore().format_for_volatile(lang=_ll)
                    if _arc_dir:
                        _add(2, _arc_dir)
                    _cast_dir = SideCastStore().format_for_volatile(lang=_ll, occupation=_occ)
                    if _cast_dir:
                        _add(3, _cast_dir)

                # Phase 7.1 Attunement & 7.2 Narrative Memory Arcs
                if not crisis_active and hasattr(self, "memory"):
                    if hasattr(self.memory, "attunement"):
                        _att_dir, _att_ids = self.memory.attunement.build_attunement_directive(
                            is_thai=_is_th,
                        )
                        if _att_dir:
                            _candidate_att_idx = _add(2, _att_dir)
                            _candidate_att_ids = _att_ids
                    if hasattr(self.memory, "narrative_arcs"):
                        _nar_dir, _nar_celeb = self.memory.narrative_arcs.format_for_volatile(
                            is_thai=_is_th,
                            max_tokens=80,
                            now=bot_now,
                        )
                        if _nar_dir:
                            _candidate_arc_idx = _add(2, _nar_dir)
                            _candidate_arc_ids = _nar_celeb

                # Phase 8.2 Couple Culture & 8.3 Co-Experience
                if not crisis_active and hasattr(self, "memory") and hasattr(self.memory, "couple_culture"):
                    _cc_dir, _cc_joke_ids = self.memory.couple_culture.format_for_volatile(
                        stage=self.memory.relationship.get_stage(),
                        is_thai=_is_th,
                        now=bot_now,
                    )
                    if _cc_dir:
                        _candidate_joke_idx = _add(2, _cc_dir)
                        _candidate_joke_ids = _cc_joke_ids
                        _candidate_comp_nick = self.memory.couple_culture.pending_companion_nickname_reaction()
                if not crisis_active:
                    from .co_experience import CoExperienceStore
                    _co_dir = CoExperienceStore().format_for_volatile(
                        self.session_id or "default",
                        is_thai=_is_th,
                        now=bot_now,
                    )
                    if _co_dir:
                        _add(1, _co_dir)
            except Exception:
                pass
        except Exception:
            pass

        # Personal upcoming dates
        try:
            from .personal_dates import PersonalDates
            _upcoming = PersonalDates().upcoming(days=7, today=bot_now.date())
            if _upcoming:
                lines = []
                for delta, it in _upcoming[:5]:
                    when = ("TODAY" if delta == 0 else
                            "tomorrow" if delta == 1 else f"in {delta} days")
                    lines.append(f"- {it.label} — {when} ({it.date})")
                _add(2, (
                    "\n## 📅 Their upcoming dates (you remembered these)\n"
                    + "\n".join(lines) +
                    "\nIf one is TODAY, lead with it warmly and personally (a "
                    "birthday gets real celebration; an interview gets a good-luck "
                    "text). If it's coming up, it's natural to mention you're "
                    "thinking about it — once, not every message."
                ))
        except Exception:
            pass

        # Cultural holidays
        try:
            from . import culture as _culture
            country = (
                config.get_str("companion", "companionCountry", default="")
                or config.get_str("user", "userCountry", default="")
                or ""
            )
            if country and country != "OTHER":
                today_d = bot_now.date()
                upcoming = _culture.get_upcoming(country, within_days=10,
                                                 from_date=today_d)[:4]
                lines = []
                for u in upcoming:
                    try:
                        d = datetime.strptime(u["date"], "%Y-%m-%d").date()
                        days = (d - today_d).days
                    except Exception:
                        continue
                    label = u.get("name") or "event"
                    emoji = u.get("emoji") or "📅"
                    sig = u.get("significance") or ""
                    when = "today" if days == 0 else (
                        "tomorrow" if days == 1 else f"in {days} days"
                    )
                    line = f"- {emoji} {label} — {when}"
                    if sig:
                        line += f" ({sig})"
                    lines.append(line)
                if lines:
                    _add(3, "\n## Upcoming Cultural Calendar\n" + "\n".join(lines))
        except Exception:
            pass

        # City local events
        try:
            from . import city as _city
            country = (
                config.get_str("companion", "companionCountry", default="")
                or config.get_str("user", "userCountry", default="") or ""
            )
            region = config.get_str("companion", "companionRegion", default="") or ""
            if country and country != "OTHER" and region:
                evs = _city.get_city_events(country, region, within_days=14,
                                            from_date=bot_now.date())[:3]
                elines: list[str] = []
                for e in evs:
                    try:
                        d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                        days = (d - bot_now.date()).days
                    except Exception:
                        continue
                    when = "today" if days == 0 else (
                        "tomorrow" if days == 1 else f"in {days} days"
                    )
                    line = f"- {e.get('emoji', '🎉')} {e.get('name', 'event')} — {when}"
                    sig = e.get("significance")
                    if sig:
                        line += f" ({sig})"
                    elines.append(line)
                if elines:
                    _add(3, f"\n## Local Events in {region}\n" + "\n".join(elines))
        except Exception:
            pass

        # Memory snapshot — fresh each turn
        try:
            boot_mem = self.memory.boot_context(max_chars=3000)
            if boot_mem:
                _add(2, "\n## Loaded Memory\n" + boot_mem)
        except Exception:
            pass

        _add(0, "\nTake the current time and your daily schedule into account when replying.")

        # Thai anti-AI-slop & natural turn rhythm (3.6 + 9.4)
        if _is_th and (self.soul_instruction or self.persona_instruction):
            try:
                from .thai_style import (
                    build_thai_rhythm_directive,
                    count_consecutive_assistant_questions,
                    count_recent_care_nagging,
                    count_recent_multi_bubble_turns,
                )
                q_streak = count_consecutive_assistant_questions(self.messages)
                nag_count = count_recent_care_nagging(self.messages)
                consec_multi, recent_multi = count_recent_multi_bubble_turns(self.messages)
                _distress_active = bool(
                    getattr(self, "_last_user_high_distress", False) or _distress_regex_hit
                )
                _add(1, build_thai_rhythm_directive(
                    q_streak,
                    care_nagging_count=nag_count,
                    user_high_distress=_distress_active,
                    companion_country=_bot_country,
                    companion_region=_bot_region,
                    local_hour=bot_now.hour,
                    consecutive_multi_bubbles=consec_multi,
                    recent_multi_bubble_count=recent_multi,
                    user_text=_last_user,
                ))
            except Exception:
                pass

        _add(0, (
            f"\n‼️ LANGUAGE: Write your ENTIRE reply in {_lln} and nothing else. "
            "Your memory, the chat history, and the user's own message may be in "
            "another language — do NOT let that change your output language. No "
            "mixing languages within a reply. Single loanwords/emoji are fine; "
            "whole phrases or sentences in another language are not."
        ))

        max_chars = config.get_int("agent", "volatileMaxChars", default=6000)
        packed, kept_indices = self._select_volatile_blocks(blocks, max_chars)
        if _candidate_diary_idx is not None and _candidate_diary_idx in kept_indices:
            self._pending_diary_ts = _candidate_diary_ts
        if _candidate_att_idx is not None and _candidate_att_idx in kept_indices:
            self._pending_attunement_ids = _candidate_att_ids
        if _candidate_arc_idx is not None and _candidate_arc_idx in kept_indices:
            self._pending_celebrated_arc_ids = _candidate_arc_ids
        if _candidate_joke_idx is not None and _candidate_joke_idx in kept_indices:
            self._pending_joke_ids = _candidate_joke_ids
            self._pending_comp_nickname = _candidate_comp_nick
        return packed

    # ── Compaction ────────────────────────────────────────────────────────────

    def compact(self, instruction: str | None = None) -> str:
        """
        Manually compact conversation history.

        Summarises older messages into a single [Compaction Summary] system
        entry, flushes important facts to long-term memory, and persists the
        summary to context/compaction/history.jsonl.

        Parameters
        ----------
        instruction : optional focus hint, e.g. "focus on open tasks"
        """
        chat_msgs = [m for m in self.messages if m.get("role") != "system"]
        if len(chat_msgs) <= self.compaction_recent_keep:
            return (
                f"Nothing to compact yet — only {len(chat_msgs)} message(s) in history "
                f"(threshold: {self.compaction_recent_keep})."
            )
        try:
            new_messages, summary = _do_compact(
                messages=self.messages,
                provider=self.provider,
                memory=self.memory,
                recent_keep=self.compaction_recent_keep,
                instruction=instruction,
            )
        except Exception as exc:
            return f"Compaction failed: {exc}"

        self.messages = new_messages
        self.compaction_count += 1

        lines = summary.splitlines()
        preview = "\n".join(lines[:5])
        if len(lines) > 5:
            preview += f"\n... ({len(lines) - 5} more lines)"
        return f"Compaction #{self.compaction_count} complete.\n\nSummary:\n{preview}"

    _memory_flushed_this_cycle: bool = False

    def _maybe_auto_compact(self, *, force_idle: bool = False) -> bool:
        """Auto-compact if the estimated token count exceeds the threshold.

        When ``idle_only_compaction`` is enabled (default), mid-chat calls only
        trigger at the emergency cap (``emergency_compaction_multiplier *
        compaction_threshold``) so live chats aren't stalled and prompt caches
        stay warm. Normal-threshold compaction runs at startup or via
        ``maybe_idle_compact()`` once the user goes idle.

        Before compacting, a proactive memory flush runs when the token
        count crosses a soft threshold (80% of the compaction threshold).
        """
        if not self.auto_compaction:
            return False

        tokens = estimate_tokens(self.messages)
        soft_threshold = int(self.compaction_threshold * 0.8)

        if not self._memory_flushed_this_cycle and tokens >= soft_threshold:
            ctx = contextvars.copy_context()
            self._bg_executor.submit(ctx.run, self._proactive_memory_flush)
            self._memory_flushed_this_cycle = True

        effective_threshold = (
            self.compaction_threshold
            if (force_idle or not self.idle_only_compaction)
            else max(
                self.compaction_threshold,
                int(self.compaction_threshold * self.emergency_compaction_multiplier),
            )
        )
        if tokens < effective_threshold:
            return False

        if self.verbose:
            logger.debug(
                "Auto-compaction triggered (tokens=%d, threshold=%d, idle=%s).",
                tokens, effective_threshold, force_idle,
            )
        try:
            new_messages, _ = _do_compact(
                messages=self.messages,
                provider=self.provider,
                memory=self.memory,
                recent_keep=self.compaction_recent_keep,
            )
            self.messages = new_messages
            self.compaction_count += 1
            self._memory_flushed_this_cycle = False
            return True
        except Exception as exc:
            if self.verbose:
                logger.debug("Auto-compaction failed (non-fatal): %s", exc)
            return False

    def maybe_idle_compact(self, idle_minutes: float = 15.0) -> bool:
        """Run normal-threshold compaction only when the session has been idle."""
        if not self.auto_compaction:
            return False
        idle_sec = max(0.0, float(idle_minutes)) * 60.0
        if (time.time() - self._last_activity_ts) < idle_sec:
            return False
        return self._maybe_auto_compact(force_idle=True)

    def _proactive_memory_flush(self) -> None:
        """Silently flush key facts to memory before compaction threshold.

        Runs once per compaction cycle when tokens cross 80% of the
        threshold. This way, important facts are persisted even if
        compaction is delayed or fails.
        """
        from .compaction import memory_flush

        chat_msgs = [m for m in self.messages if m.get("role") != "system"]
        if len(chat_msgs) < 4:
            return
        try:
            saved = memory_flush(chat_msgs, self.provider, self.memory)
            if self.verbose and saved:
                logger.debug("Proactive memory flush saved %d fact(s).", saved)
        except Exception as exc:
            logger.debug("Proactive memory flush failed (non-fatal): %s", exc)

    # ── Soul Mate: affect update ──────────────────────────────────────────────

    def _update_affect(self, user_input: str, response: str) -> None:
        """Run emotional analysis as a side-effect of chat().

        Uses the existing provider to extract sentiment, topic, and summary
        from the user's message and the assistant's response.  All errors
        are silently caught — the affect modules are best-effort.

        Runs asynchronously on the background executor to avoid blocking
        the response path with a second LLM call.
        """
        if not user_input or not isinstance(user_input, str):
            return

        ctx = contextvars.copy_context()
        self._bg_executor.submit(ctx.run, self._do_affect_analysis, user_input, response)

    def _do_affect_analysis(self, user_input: str, response: str) -> None:
        """Actually perform unified post-turn sidecar analysis (runs serialized in background)."""
        with self._affect_lock:
            self._do_affect_analysis_locked(user_input, response)

    def _do_affect_analysis_locked(self, user_input: str, response: str) -> None:
        from .turn_sidecar import TurnSidecar

        comp_name = config.get_str("companion", "companionName", default="")
        try:
            parsed = TurnSidecar.analyze(
                self.provider,
                user_input,
                response,
                companion_name=comp_name,
            )
        except Exception:
            logger.debug("Turn sidecar failed (non-fatal)", exc_info=True)
            return
        if parsed is None:
            return

        try:
            sentiment = parsed.sentiment
            intensity = parsed.intensity
            topic = parsed.topic
            summary = parsed.summary

            # Update emotional graph
            self.memory.emotional_graph.add_event(
                topic=topic,
                sentiment=sentiment,
                intensity=intensity,
                context_summary=summary,
            )

            # Update relationship store (4.2 target distinction + 4.3 hybrid progression)
            self.memory.relationship.update_from_sentiment(
                sentiment,
                intensity,
                target=parsed.sentiment_target,
            )

            # Continuous Emotion State & Healthy Conflict / Repair (5.1 + 5.2)
            from . import safety as _safety

            self._last_user_high_distress = bool(
                sentiment == "negative"
                and parsed.sentiment_target == "external"
                and intensity >= 0.6
            )
            if hasattr(self.memory, "emotion_state"):
                self.memory.emotion_state.apply_turn_signal(
                    sentiment,
                    intensity,
                    distress_target=parsed.sentiment_target,
                    conflict_signal=parsed.conflict_signal,
                    repair_signal=parsed.repair_signal,
                    companion_emotion=parsed.companion_emotion,
                    reason=parsed.conflict_reason or summary,
                )

            if hasattr(self.memory, "conflict"):
                sens = config.conflict_sensitivity()
                rel_stage = self.memory.relationship.get_stage()
                crisis_now = _safety.detect_crisis(user_input) or bool(getattr(self, "_crisis_soft", False))
                distress_now = self._last_user_high_distress or bool(_safety._DISTRESS_RE.search(user_input or ""))
                if self.memory.conflict.is_active(sensitivity=sens):
                    c_res = self.memory.conflict.advance_turn(
                        repair_signal=parsed.repair_signal,
                        escalated=(parsed.conflict_signal and parsed.sentiment_target == "companion"),
                        sensitivity=sens,
                    )
                    if c_res.get("resolved"):
                        self.memory.relationship.apply_repair_bonus(
                            trust_delta=float(c_res.get("trust_bonus", 2.5)),
                            understanding_delta=float(c_res.get("understanding_bonus", 2.5)),
                        )
                        if hasattr(self.memory, "emotion_state"):
                            self.memory.emotion_state.soothe_conflict()
                elif parsed.conflict_signal or (
                    sentiment == "negative" and parsed.sentiment_target == "companion" and intensity >= 0.45
                ):
                    sev = parsed.conflict_severity or (2 if intensity >= 0.7 else 1)
                    triggered = self.memory.conflict.trigger_rupture(
                        topic=topic,
                        reason=parsed.conflict_reason or summary or topic,
                        severity=sev,
                        stage=rel_stage,
                        sensitivity=sens,
                        intensity=intensity,
                        body_energy=int(getattr(self, "_last_body_energy", 7)),
                        crisis_active=crisis_now,
                        user_high_distress=distress_now,
                    )
                    if triggered and hasattr(self.memory, "emotion_state"):
                        self.memory.emotion_state.apply_stimulus(
                            "hurt",
                            min(0.45, 0.18 * sev),
                            reason=parsed.conflict_reason or topic,
                            source="conflict",
                        )

            # Threshold-triggered Reflex evaluation (5.3, zero extra LLM calls)
            _is_th_lang = self._is_thai_lang(self._configured_lang())
            if hasattr(self.memory, "reflex") and hasattr(self.memory, "emotion_state"):
                try:
                    c_status = (
                        self.memory.conflict.get_state(sensitivity=config.conflict_sensitivity()).get("status", "none")
                        if hasattr(self.memory, "conflict") else "none"
                    )
                    emo_vals = self.memory.emotion_state.decay()
                    self.memory.reflex.evaluate_reflexes(
                        emo_vals,
                        hours_silent=0.0,
                        stage=self.memory.relationship.get_stage(),
                        conflict_status=c_status,
                        provider=None,
                        is_thai=_is_th_lang,
                    )
                except Exception:
                    pass

            # Milestone Gate (4.3): confirm dating + record anniversary when accepted
            _newly_seeded_milestones: list[str] = []
            if parsed.confession_signal and self.memory.relationship.can_accept_confession():
                if self.memory.relationship.confirm_dating():
                    anniv = self.memory.milestones.set_dating_anniversary()
                    _newly_seeded_milestones.append("official_dating")
                    try:
                        from . import lang as _lang
                        from .personal_dates import PersonalDates
                        label = "วันครบรอบเป็นแฟน" if _lang.is_thai() else "Our anniversary"
                        PersonalDates().add(anniv, label, recurring=True)
                    except Exception:
                        pass

            # Update timeline
            sentiment_score = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}.get(sentiment, 0.0)
            event = TimelineEvent(
                timestamp=datetime.now().isoformat(timespec="seconds"),
                session_id=self.session_id or "default",
                topic=topic,
                summary=summary,
                sentiment=sentiment_score * intensity,
                keywords=[topic] if topic else [],
            )
            self.memory.timeline.add_event(event)

            # Companion Self-Fact Consistency (3.1): store any new self-facts
            for fact in parsed.companion_facts:
                k = fact.get("key", "")
                v = fact.get("value", "")
                if k and v:
                    self.memory.remember_companion_fact(k, v)

            # Today's Self-State Ledger (9.3): persist daily routine/state claims
            _today_claims = getattr(parsed, "today_state_claims", None) or []
            if _today_claims:
                try:
                    from . import life_sim as _life_sim
                    from . import timectx as _tctx

                    _life_sim.TodayStateLedger().record_claims(
                        _today_claims,
                        session_id=self.session_id or "default",
                        now=_tctx.now_in_bot_tz(),
                    )
                except Exception:
                    pass

            # Personal Mini-Arc updates (6.2) from single-call sidecar
            if parsed.user_advice_given or parsed.arc_update:
                try:
                    from .life_world import MiniArcStore
                    _arc_store = MiniArcStore()
                    _open_arcs = _arc_store.list_open(owner="companion")
                    if _open_arcs:
                        _top_arc = _open_arcs[0]
                        if parsed.user_advice_given:
                            _arc_store.record_user_advice(
                                _top_arc.id,
                                summary or (user_input or "")[:160],
                            )
                        if parsed.arc_update:
                            _arc_store.advance_arc(_top_arc.id, stage_note=parsed.arc_update)
                except Exception:
                    pass

            # Milestone checks (only if first_chat_date is already set, else set it once)
            if not self.memory.milestones.get_data().get("first_chat_date"):
                self.memory.milestones.ensure_first_chat_date()

            # Check for deep emotion
            if sentiment == "negative" and intensity > 0.7:
                if not self.memory.milestones.get_data().get("deep_emotion_detected"):
                    _newly_seeded_milestones.append("first_deep_emotion")
                self.memory.milestones.set_deep_emotion_detected()

            # Check milestones — use a cache-friendly count (len of storage data dict, not file)
            memory_count = len(self.memory.storage.data)
            proactive_count = self.memory.milestones.get_data().get("total_proactive_messages", 0)
            triggered = self.memory.milestones.check_milestones(
                memory_entries=memory_count,
                proactive_count=proactive_count,
            )
            if triggered and self.verbose:
                for msg in triggered:
                    logger.info("[SoulMate Milestone] %s", msg)

            # Phase 7.1 Attunement, 7.2 Narrative Arcs, 7.3 Soul Crystallization
            if hasattr(self.memory, "attunement"):
                try:
                    self.memory.attunement.apply_sidecar(parsed, user_input)
                except Exception:
                    pass

            if getattr(parsed, "narrative_arc", None) and hasattr(self.memory, "narrative_arcs"):
                try:
                    self.memory.narrative_arcs.apply_sidecar_update(parsed.narrative_arc)
                except Exception:
                    pass

            if hasattr(self.memory, "soul_crystals"):
                try:
                    self.memory.soul_crystals.record_turn()
                    crys = getattr(parsed, "crystallization_candidate", None) or {}
                    if crys.get("moment") and crys.get("why_it_matters"):
                        self.memory.soul_crystals.queue_candidate(
                            crys["moment"],
                            crys["why_it_matters"],
                            float(crys.get("resonance") or 0.0),
                            source="sidecar",
                        )
                    if _newly_seeded_milestones:
                        from .memory.milestones import build_crystallization_seed
                        for mid in _newly_seeded_milestones:
                            seed = build_crystallization_seed(mid, is_thai=_is_th_lang)
                            if seed:
                                self.memory.soul_crystals.queue_candidate(
                                    seed[0], seed[1], seed[2], source=f"milestone:{mid}",
                                )
                    if self.memory.soul_crystals.should_run_review():
                        promoted = self.memory.soul_crystals.run_review_pass(provider=None)
                        if promoted:
                            self._refresh_static_system_prompt()
                except Exception:
                    pass

            # Phase 8.1 Micro Follow-up Engine & 8.2 Couple Culture
            mf = getattr(parsed, "micro_followup", None) or {}
            if isinstance(mf, dict) and mf.get("label"):
                try:
                    from datetime import timedelta

                    from . import timectx as _tctx
                    from .personal_dates import PersonalDates
                    hours = float(mf.get("check_in_hours") or 12.0)
                    check_dt = _tctx.now_in_bot_tz().replace(tzinfo=None) + timedelta(hours=max(1.0, min(168.0, hours)))
                    check_iso = check_dt.isoformat(timespec="seconds")
                    mf_kind = str(mf.get("kind") or "event").strip().lower()
                    mf_label = str(mf["label"]).strip()
                    mf_note = str(mf.get("note") or "").strip()
                    if mf_kind == "craving" and hasattr(self, "_wishlist"):
                        self._wishlist.add(
                            mf_label,
                            urgency="high" if hours <= 24 else "medium",
                            check_in_after=check_iso,
                            kind="craving",
                        )
                    else:
                        PersonalDates().add_ephemeral_followup(
                            mf_label,
                            check_in_after=check_iso,
                            kind=mf_kind if mf_kind in ("appointment", "health", "ephemeral") else "ephemeral",
                            note=mf_note,
                        )
                except Exception:
                    pass

            if getattr(parsed, "couple_culture", None) and hasattr(self.memory, "couple_culture"):
                try:
                    self.memory.couple_culture.apply_sidecar(
                        parsed,
                        stage=self.memory.relationship.get_stage(),
                        companion_name=config.get_str("companion", "companionName", default=""),
                    )
                except Exception:
                    pass

        except Exception:
            logger.debug("Affect persistence failed (non-fatal)", exc_info=True)

    # ── Session management ─────────────────────────────────────────────────

    def _record_return_from_silence(self, user_input: str | list) -> None:
        """Update silence loneliness & absence pout when returning after long absence."""
        hours = float(getattr(self, "_absence_hours", 0.0) or 0.0)
        if hours < 18.0 or not hasattr(self, "memory"):
            return
        try:
            from . import safety as _safety
            stage = self.memory.relationship.get_stage()
            if hasattr(self.memory, "emotion_state"):
                self.memory.emotion_state.apply_silence(hours, stage=stage)
            if hasattr(self.memory, "conflict"):
                sens = config.conflict_sensitivity()
                crisis_now = _safety.detect_crisis(user_input)
                distress_now = bool(_safety._DISTRESS_RE.search(_safety._flatten(user_input)))
                self.memory.conflict.check_absence_trigger(
                    hours,
                    stage=stage,
                    sensitivity=sens,
                    crisis_active=crisis_now,
                    user_high_distress=distress_now,
                )
        except Exception:
            pass

    def clear_history(self) -> None:
        """Clear conversation history but keep the agent intact.

        Preserves loaded skills, memory, RAG, provider, and all config.
        Only resets messages to a fresh system prompt and clears
        conversation-specific state.
        """
        self.messages.clear()
        self.loaded_skill_names.clear()
        self.compaction_count = 0
        self._pending_attachments.clear()
        self._last_user_high_distress = False
        self._pending_diary_ts = None
        self._pending_attunement_ids = []
        self._pending_celebrated_arc_ids = []
        self._pending_joke_ids = []
        self._pending_comp_nickname = ""
        self._absence_hours = 0.0
        self._session_start_ts = time.time()
        self._init_system_prompt()

    def _maybe_clear_history_after_turn(self) -> None:
        """Run any deferred ``clear_chat_history`` requested via tool call.

        The clear is deferred to AFTER the response is generated so the
        running chat loop doesn't lose its messages mid-flight.
        """
        if not self._pending_clear_history:
            return
        reason = self._pending_clear_reason
        self._pending_clear_history = False
        self._pending_clear_reason = ""
        logger.info("[Agent] Deferred clear_chat_history (%s)", reason or "no reason")
        self.clear_history()

        # Also purge this session's indexed turns so a user-initiated wipe is
        # honoured everywhere — including the FTS5 transcript recall path.
        idx = getattr(self, "_session_index", None)
        sid = getattr(self, "_session_id", None) or getattr(self, "session_id", None)
        if idx is not None and sid:
            try:
                removed = idx.clear_session(sid)
                logger.info("[Agent] Cleared %d indexed turns for session '%s'", removed, sid)
            except Exception as exc:
                logger.warning("[Agent] Failed to clear indexed turns: %s", exc)

    # ── Main chat loop ────────────────────────────────────────────────────────

    def generate_first_greeting(self) -> dict:
        """Generate and store the companion's opening greeting if history is empty."""
        from . import lang as _lang
        from . import timectx
        from .first_meet import build_first_greeting, build_starter_chips

        stage = "just_met"
        try:
            stage = self.memory.relationship.get_stage()
        except Exception:
            pass

        chat_msgs = [m for m in self.messages if m.get("role") != "system"]
        if chat_msgs:
            return {"greeting": "", "starters": [], "stage": stage}

        is_th = _lang.is_thai()
        mem = {}
        try:
            mem = self.memory.list_all()
        except Exception:
            pass
        bot_name = mem.get("bot_name") or config.get_str("companion", "companionName", default="")
        user_name = mem.get("user_name") or config.get_str("companion", "userName", default="")
        bot_hour = timectx.now_in_bot_tz().hour
        sys_prompt = self.messages[0].get("content", "") if self.messages else ""

        greeting = build_first_greeting(
            stage=stage,
            bot_name=bot_name,
            user_name=user_name,
            is_thai=is_th,
            bot_hour=bot_hour,
            provider=self.provider,
            system_prompt=sys_prompt,
        )
        starters = build_starter_chips(stage, is_thai=is_th)

        if greeting:
            self.messages.append({"role": "assistant", "content": greeting})
            save_fn = getattr(self, "_save", None)
            if callable(save_fn):
                try:
                    save_fn()
                except Exception:
                    pass

        return {"greeting": greeting, "starters": starters, "stage": stage}

    def caption_for_selfie(self, activity_hint: str = "") -> str:
        """One short, in-character caption for a just-taken selfie.

        No tools, no chat history — just the persona voice.  Used by scheduled /
        proactive selfies so the caption is natural, NOT the raw plan slot
        ("15:30 · …") which leaks the internal schedule format and meta actions.
        """
        sys_msgs = [m for m in self.messages if m.get("role") == "system"]
        req = (
            "You just took a selfie to send to them. Write ONE short caption in "
            "your own voice — casual and warm, like a real person texting a photo "
            "(max ~12 words). Do NOT include a timestamp, do NOT narrate your "
            "schedule or actions (e.g. 'sent a message', 'paused the screen'), and "
            "no quotation marks. Reply with ONLY the caption, in your configured "
            "language."
        )
        if activity_hint:
            req += (
                "\nWhat you're doing right now (rephrase naturally; if it describes "
                "an action rather than a visible scene, just caption the mood "
                f"instead): {activity_hint[:120]}"
            )
        try:
            resp = self.provider.chat(
                messages=sys_msgs + [{"role": "user", "content": req}], tools=[],
            )
            cap = (resp.choices[0].message.content or "").strip().strip('"').strip()
            return cap.splitlines()[0][:120] if cap else ""
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Agent] caption_for_selfie failed: %s", exc)
            return ""

    def _safety_guard(self, user_input) -> str | None:
        """Two-tier crisis guardrail, run before the companion model sees the turn.

        Returns a hardcoded, localized crisis message (to send verbatim, bypassing
        the LLM) when risk is high; otherwise returns None.  On 'concern' it sets
        ``self._crisis_soft`` so the volatile context injects the soft directive
        and the companion replies with care + resources.
        """
        from . import safety
        self._crisis_soft = False
        try:
            enabled = config.get_bool("safety", "classifier", default=True)
        except Exception:
            enabled = True
        try:
            risk = safety.classify_risk(user_input, self.provider, model_enabled=enabled)
        except Exception as exc:
            logger.warning("[Agent] safety guard error: %s", exc)
            risk = "crisis" if safety.detect_crisis(user_input) else "none"
        if risk == "none":
            return None
        if risk == "concern":
            self._crisis_soft = True
            return None
        # risk == "crisis" → hard, deterministic intervention
        _lang = self._configured_lang()
        _country = (
            config.get_str("user", "userCountry", default="")
            or config.get_str("companion", "companionCountry", default="")
            or ""
        )
        logger.warning("[Agent] CRISIS detected — returning hardcoded intervention")
        return safety.crisis_message(_country, _lang)

    def _finalize_reply(
        self,
        user_input: str | list,
        message_obj: Any,
        turn_tools_called: set[str],
    ) -> str:
        """Apply Thai anti-slop cleanup, record say-vs-do telemetry, and finalize turn."""
        msg_dump = message_obj.model_dump()
        response_text = msg_dump.get("content") or ""
        if response_text and self._is_thai_companion():
            try:
                from .thai_style import clean_thai_ai_slop
                cleaned = clean_thai_ai_slop(
                    response_text,
                    user_text=self._extract_plain_text(user_input),
                )
                response_text = cleaned
                msg_dump["content"] = cleaned
            except Exception:
                pass

        self.messages.append(msg_dump)

        if response_text:
            try:
                from .say_vs_do import record_say_vs_do
                record_say_vs_do(
                    response_text,
                    turn_tools_called,
                    session_id=self.session_id,
                )
            except Exception:
                pass

        if getattr(self, "_pending_diary_ts", None):
            try:
                self.memory.reflex.mark_delivered(self._pending_diary_ts)
            except Exception:
                pass
            self._pending_diary_ts = None

        if getattr(self, "_pending_attunement_ids", None) and hasattr(self, "memory") and hasattr(self.memory, "attunement"):
            try:
                self.memory.attunement.mark_addressed(self._pending_attunement_ids)
            except Exception:
                pass
            self._pending_attunement_ids = []

        if getattr(self, "_pending_celebrated_arc_ids", None) and hasattr(self, "memory") and hasattr(self.memory, "narrative_arcs"):
            try:
                self.memory.narrative_arcs.mark_celebrated(self._pending_celebrated_arc_ids)
            except Exception:
                pass
            self._pending_celebrated_arc_ids = []

        if getattr(self, "_pending_joke_ids", None) and hasattr(self, "memory") and hasattr(self.memory, "couple_culture"):
            try:
                self.memory.couple_culture.detect_used_jokes(response_text, self._pending_joke_ids)
            except Exception:
                pass
            self._pending_joke_ids = []

        if getattr(self, "_pending_comp_nickname", "") and hasattr(self, "memory") and hasattr(self.memory, "couple_culture"):
            try:
                self.memory.couple_culture.acknowledge_companion_nickname_reaction(self._pending_comp_nickname)
            except Exception:
                pass
            self._pending_comp_nickname = ""

        self._update_affect(user_input, response_text)
        self._maybe_clear_history_after_turn()
        return response_text

    def is_special_voice_moment(
        self,
        now: datetime | None = None,
        *,
        user_text: str = "",
    ) -> dict[str, bool]:
        """Return special-occasion flags for Phase 8.4 emotional voice surprises."""
        from . import safety as _safety
        from . import timectx
        cur = now or timectx.now_in_bot_tz()
        today = cur.date()
        is_birthday = False
        is_anniversary = False
        try:
            from .personal_dates import PersonalDates
            for hit in PersonalDates().today_hits(today=today):
                lbl = (hit.label or "").lower()
                if any(w in lbl for w in ("birthday", "วันเกิด", "hbd", "เกิด", "生日")):
                    is_birthday = True
                if any(w in lbl for w in ("anniversary", "ครบรอบ", "เป็นแฟน", "คบ", "周年")):
                    is_anniversary = True
        except Exception:
            pass
        try:
            if hasattr(self, "memory") and hasattr(self.memory, "milestones"):
                is_spec, label = self.memory.milestones.is_special_day(today=today)
                if is_spec:
                    lbl = (label or "").lower()
                    if any(w in lbl for w in ("anniversary", "ครบรอบ", "dating", "first")):
                        is_anniversary = True
        except Exception:
            pass
        high_distress = bool(getattr(self, "_last_user_high_distress", False))
        if not high_distress and user_text:
            if _safety._DISTRESS_RE.search(user_text) or re.search(
                r"(เหนื่อยมาก|ไม่ไหวแล้ว|หมดแรง|ท้อมาก|เครียดมาก|exhausted|so tired|burnout)",
                user_text,
                re.IGNORECASE,
            ):
                high_distress = True
        return {
            "is_birthday": is_birthday,
            "is_anniversary": is_anniversary,
            "user_high_distress": high_distress,
        }

    def chat(self, user_input: str | list, **kwargs) -> str:
        """Send *user_input* to the LLM and return the final text response.

        *user_input* can be a plain string or a content-array for
        multimodal input (e.g. ``[{"type":"text","text":"..."}, {"type":"image_url",...}]``).
        """
        user_input = self._normalize_input(user_input)
        if any(m.get("role") == "user" for m in self.messages):
            self._absence_hours = max(0.0, (time.time() - self._last_activity_ts) / 3600.0)
            self._record_return_from_silence(user_input)
        self._last_activity_ts = time.time()
        if not getattr(self, "_in_proactive_turn", False):
            try:
                from . import proactive_state as _pstate
                _sid = getattr(self, "_session_id", None) or getattr(self, "session_id", None) or "default"
                _pstate.record_user_activity(_sid)
            except Exception:
                pass

        # Daily-message quota gate — refuse BEFORE the LLM call to protect
        # the operator's shared API key from runaway agents. Recorded only
        # after the user message is actually accepted into history.
        from .quota import check_messages, record_message
        refusal = check_messages()
        if refusal:
            logger.info("[Agent] quota refused chat: %s", refusal)
            return refusal

        self.messages.append({"role": "user", "content": user_input})
        record_message()

        _log_detail({
            "event": "user_input",
            "content": user_input if isinstance(user_input, str) else "(multimodal)",
        })

        # Crisis guardrail — runs before the companion model. On high risk we
        # return a hardcoded, localized crisis message and never call the LLM.
        _guard = self._safety_guard(user_input)
        if _guard is not None:
            self._last_busy_mode_active = False
            self._last_life_status = {}
            try:
                from . import life_sim as _life_sim
                _life_sim.clear_pending_callbacks(self.session_id)
            except Exception:
                pass
            self.messages.append({"role": "assistant", "content": _guard})
            _log_detail({"event": "safety_intervention", "risk": "crisis"})
            return _guard

        current_tools = self._build_tools()
        tool_rounds = 0
        turn_tools_called: set[str] = set()
        chat_start = time.monotonic()

        while True:
            try:
                self._maybe_auto_compact()
                messages_to_send = self._get_pruned_messages()

                if self.show_full_context:
                    logger.debug(
                        "Context window (%d messages):\n%s",
                        len(messages_to_send),
                        json.dumps(messages_to_send, indent=2, ensure_ascii=False),
                    )

                response = self.provider.chat(
                    messages=messages_to_send,
                    tools=current_tools,
                    tool_choice="auto",
                )
                message = response.choices[0].message

                if not message.tool_calls:
                    _log_detail({
                        "event": "response",
                        "tool_rounds": tool_rounds,
                        "elapsed_ms": int((time.monotonic() - chat_start) * 1000),
                        "response_len": len(message.content or ""),
                    })
                    return self._finalize_reply(user_input, message, turn_tools_called)

                tool_rounds += 1
                if tool_rounds > self.MAX_TOOL_ROUNDS:
                    msg_dump = message.model_dump()
                    self.messages.append(msg_dump)

                    # Provide stub responses for every tool_call so the
                    # history stays valid for the API (each tool_call_id
                    # MUST have a matching tool-role message).
                    for tc in message.tool_calls:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "(skipped — tool-call limit reached)",
                        })

                    limit_msg = (
                        f"Reached the maximum of {self.MAX_TOOL_ROUNDS} tool-call rounds. "
                        "Please provide a final answer with the information gathered so far."
                    )
                    self.messages.append({"role": "system", "content": limit_msg})
                    if self.verbose:
                        logger.debug("Tool round limit (%d) reached, forcing text reply.", self.MAX_TOOL_ROUNDS)
                    try:
                        final = self.provider.chat(
                            messages=self._get_pruned_messages(),
                            tools=current_tools,
                            tool_choice="none",
                        )
                        final_msg = final.choices[0].message
                        return self._finalize_reply(user_input, final_msg, turn_tools_called)
                    except Exception as exc:
                        self._clear_pending_volatile_acks()
                        return f"Error (after hitting tool limit): {exc}"

                self.messages.append(message.model_dump())
                self.pending_injections = []

                tool_calls = message.tool_calls
                tool_calls = self._cap_parallel_skills(tool_calls)
                for tc in tool_calls:
                    turn_tools_called.add(tc.function.name)

                _log_detail({
                    "event": "tool_calls",
                    "round": tool_rounds,
                    "calls": [
                        {"name": tc.function.name, "args": tc.function.arguments}
                        for tc in tool_calls
                    ],
                })

                t0 = time.monotonic()
                results: dict[str, str] = {}
                with ThreadPoolExecutor(max_workers=min(len(tool_calls), 16)) as pool:
                    futures = {
                        pool.submit(self._execute_tool_call, tc): tc
                        for tc in tool_calls
                    }
                    for future in as_completed(futures, timeout=self.TOOL_TIMEOUT):
                        tc = futures[future]
                        try:
                            results[tc.id] = future.result()
                        except Exception as exc:
                            results[tc.id] = f"Error: {exc}"
                for tc in tool_calls:
                    if tc.id not in results:
                        results[tc.id] = (
                            f"Error: tool '{tc.function.name}' timed out "
                            f"after {self.TOOL_TIMEOUT}s"
                        )
                _log_detail({
                    "event": "tool_results",
                    "round": tool_rounds,
                    "count": len(tool_calls),
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "tools": [tc.function.name for tc in tool_calls],
                })
                for tc in tool_calls:
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": results[tc.id],
                    })

                for injection in self.pending_injections:
                    self.messages.append({"role": "system", "content": injection})
                self.pending_injections = []

            except FuturesTimeout:
                logger.warning("Tool execution timed out at round %d", tool_rounds)
                for tc in tool_calls:
                    if tc.id not in results:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"Error: timed out after {self.TOOL_TIMEOUT}s",
                        })
                continue
            except Exception as exc:
                self._clear_pending_volatile_acks()
                logger.exception("Critical error in Agent.chat()")
                return f"Error: {exc}"

    def chat_stream(
        self,
        user_input: str | list,
        on_token: object = None,
    ) -> str:
        """Streaming variant of ``chat()``.

        *user_input* can be a plain string or a multimodal content array.
        *on_token* is called with each text chunk as it arrives.
        Returns the full final text, same as ``chat()``.
        """
        user_input = self._normalize_input(user_input)
        if any(m.get("role") == "user" for m in self.messages):
            self._absence_hours = max(0.0, (time.time() - self._last_activity_ts) / 3600.0)
            self._record_return_from_silence(user_input)
        self._last_activity_ts = time.time()
        if not getattr(self, "_in_proactive_turn", False):
            try:
                from . import proactive_state as _pstate
                _sid = getattr(self, "_session_id", None) or getattr(self, "session_id", None) or "default"
                _pstate.record_user_activity(_sid)
            except Exception:
                pass

        # Optional self-imposed daily cap, same as chat().
        from .quota import check_messages, record_message
        refusal = check_messages()
        if refusal:
            logger.info("[Agent] quota refused chat_stream: %s", refusal)
            if callable(on_token):
                try:
                    on_token(refusal)
                except Exception:
                    pass
            return refusal

        self.messages.append({"role": "user", "content": user_input})
        record_message()
        _log_detail({
            "event": "user_input",
            "content": user_input if isinstance(user_input, str) else "(multimodal)",
        })

        # Crisis guardrail — hardcoded intervention, streamed as one chunk.
        _guard = self._safety_guard(user_input)
        if _guard is not None:
            self._last_busy_mode_active = False
            self._last_life_status = {}
            try:
                from . import life_sim as _life_sim
                _life_sim.clear_pending_callbacks(self.session_id)
            except Exception:
                pass
            self.messages.append({"role": "assistant", "content": _guard})
            _log_detail({"event": "safety_intervention", "risk": "crisis"})
            if callable(on_token):
                try:
                    on_token(_guard)
                except Exception:
                    pass
            return _guard

        current_tools = self._build_tools()
        tool_rounds = 0
        turn_tools_called: set[str] = set()
        chat_start = time.monotonic()

        while True:
            try:
                self._maybe_auto_compact()
                messages_to_send = self._get_pruned_messages()

                gen = self.provider.chat_stream(
                    messages=messages_to_send,
                    tools=current_tools,
                    tool_choice="auto",
                )
                sanitizer = (
                    _ThaiStreamSanitizer(
                        on_token,
                        user_text=self._extract_plain_text(user_input),
                    )
                    if (callable(on_token) and self._is_thai_companion())
                    else None
                )
                response = None
                while True:
                    try:
                        chunk = next(gen)
                        if chunk.get("type") == "text_delta" and callable(on_token):
                            if sanitizer is not None:
                                sanitizer.feed(chunk["text"])
                            else:
                                on_token(chunk["text"])
                    except StopIteration as si:
                        response = si.value
                        break

                if response is None:
                    self._clear_pending_volatile_acks()
                    return ""

                message = response.choices[0].message
                if sanitizer is not None:
                    sanitizer.flush()

                if not message.tool_calls:
                    _log_detail({
                        "event": "response",
                        "tool_rounds": tool_rounds,
                        "elapsed_ms": int(
                            (time.monotonic() - chat_start) * 1000
                        ),
                        "response_len": len(message.content or ""),
                    })
                    return self._finalize_reply(user_input, message, turn_tools_called)

                tool_rounds += 1
                if tool_rounds > self.MAX_TOOL_ROUNDS:
                    msg_dump = message.model_dump()
                    self.messages.append(msg_dump)
                    for tc in message.tool_calls:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "(skipped — tool-call limit reached)",
                        })
                    limit_msg = (
                        f"Reached the maximum of {self.MAX_TOOL_ROUNDS} "
                        "tool-call rounds. Provide a final answer."
                    )
                    self.messages.append(
                        {"role": "system", "content": limit_msg}
                    )
                    try:
                        final = self.provider.chat(
                            messages=self._get_pruned_messages(),
                            tools=current_tools,
                            tool_choice="none",
                        )
                        final_msg = final.choices[0].message
                        final_text = self._finalize_reply(user_input, final_msg, turn_tools_called)
                        if callable(on_token) and final_text:
                            on_token(final_text)
                        return final_text
                    except Exception as exc:
                        self._clear_pending_volatile_acks()
                        return f"Error (after hitting tool limit): {exc}"

                self.messages.append(message.model_dump())
                self.pending_injections = []

                tool_calls = message.tool_calls
                tool_calls = self._cap_parallel_skills(tool_calls)
                for tc in tool_calls:
                    turn_tools_called.add(tc.function.name)

                if on_token:
                    names = ", ".join(tc.function.name for tc in tool_calls)
                    on_token(f"\n\n`[calling: {names}]`\n\n")

                results: dict[str, str] = {}
                with ThreadPoolExecutor(
                    max_workers=min(len(tool_calls), 16),
                ) as pool:
                    futures = {
                        pool.submit(self._execute_tool_call, tc): tc
                        for tc in tool_calls
                    }
                    for future in as_completed(
                        futures, timeout=self.TOOL_TIMEOUT
                    ):
                        tc = futures[future]
                        try:
                            results[tc.id] = future.result()
                        except Exception as exc:
                            results[tc.id] = f"Error: {exc}"
                for tc in tool_calls:
                    if tc.id not in results:
                        results[tc.id] = (
                            f"Error: tool '{tc.function.name}' timed out "
                            f"after {self.TOOL_TIMEOUT}s"
                        )
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": results[tc.id],
                    })

                for injection in self.pending_injections:
                    self.messages.append(
                        {"role": "system", "content": injection}
                    )
                self.pending_injections = []

            except FuturesTimeout:
                logger.warning("Tool execution timed out in stream round %d", tool_rounds)
                for tc in tool_calls:
                    if tc.id not in results:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"Error: timed out after {self.TOOL_TIMEOUT}s",
                        })
                continue
            except Exception as exc:
                self._clear_pending_volatile_acks()
                logger.exception("Critical error in Agent.chat_stream()")
                return f"Error: {exc}"
