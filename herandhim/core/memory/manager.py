"""
MemoryManager — long-term key-value memory with hybrid RAG recall and Soul Mate features.

Storage
-------
Memories are stored as Markdown files:
  - MEMORY.md        — curated long-term memory (latest value per key)
  - YYYY-MM-DD.md    — daily append-only log

Soul Mate extensions
--------------------
  - EmotionalGraph      — time-series emotion memory (affect/emotional_graph.jsonl)
  - TemporalMemoryIndex — timeline event index (memory/timeline.jsonl)
  - MilestoneManager    — relationship milestones (relationship/milestones.json)
  - RelationshipStore   — relationship dimensions (affect/relationship.json)

When writing, both MEMORY.md and today's daily log are updated.
When reading, MEMORY.md is the source of truth (holds latest per key).
Conflict resolution: if the same key is written multiple times, the most
recent write wins (MEMORY.md is always overwritten with the latest value).
When a provider is attached, remember() additionally runs write-time
consolidation (see consolidation.py) so near-duplicate keys and
contradictions are merged instead of stacking.

Per-group isolation
-------------------
When ``global_memory_dir`` is set, recall merges results from BOTH the
local (group-specific) memory AND the global (shared) memory.  Writes
always go to the local memory only.  This lets each Telegram/Discord/
WhatsApp group maintain private memories while still having access to
shared knowledge.

Recall
------
When a specific query is given, the manager converts every memory entry into a
short "chunk"  ("{key}: {value}")  and runs hybrid sparse + dense retrieval to
return the most relevant ones.  When the query is empty or "*", ALL memories
are returned (full-dump mode, used by compaction).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading

from ..attunement import AttunementStore
from ..emotion_state import EmotionalState
from ..reflex import ReflexStore
from ..retrieval.retriever import HybridRetriever
from .conflict import ConflictStore
from .couple_culture import CoupleCultureStore
from .emotional_graph import EmotionalGraph, RelationshipStore
from .milestones import MilestoneManager
from .narrative_arcs import NarrativeArcStore
from .soul_crystallization import SoulCrystallizationStore
from .storage import MemoryStorage
from .temporal_index import TemporalMemoryIndex

logger = logging.getLogger(__name__)

_DUMP_TRIGGERS = {"", "*", "all", "everything"}


class MemoryManager:
    """
    Manages long-term memories stored as Markdown files.

    Parameters
    ----------
    memory_dir        : path to the local memory directory.
    global_memory_dir : optional path to a shared/global memory directory.
                        When set, recall() merges results from both local and
                        global stores.  Writes always go to local only.
    use_dense         : include embedding retrieval for recall (False by default
                        — BM25 alone is fast and sufficient for small corpora).
    provider          : optional LLMProvider; when set, remember() consolidates
                        each write against similar existing memories (Mem0-lite).
                        Disable with memory.consolidation=false or
                        HERANDHIM_MEMORY_CONSOLIDATION=false.
    """

    def __init__(
        self,
        memory_dir: str | None = None,
        global_memory_dir: str | None = None,
        use_dense: bool = False,
        provider=None,
    ) -> None:
        import os as _os

        from ... import config as _cfg

        if memory_dir is None:
            memory_dir = _os.path.join(str(_cfg.HERANDHIM_HOME), "context", "memory")

        self._provider = provider
        self._consolidation_enabled = _cfg.get_bool(
            "memory", "consolidation",
            env="HERANDHIM_MEMORY_CONSOLIDATION", default=True,
        )

        self.storage = MemoryStorage(memory_dir)
        self._global_storage: MemoryStorage | None = None
        if global_memory_dir and _os.path.isdir(global_memory_dir):
            self._global_storage = MemoryStorage(global_memory_dir)
        self._use_dense = use_dense

        # ── Soul Mate extensions ──────────────────────────────────────────
        # Derive affect/relationship dirs from memory_dir so they follow
        # per-group isolation when memory_dir is under groups/<session>/.
        # memory_dir is already per-group when per_group_isolation is enabled.
        _memory_dir = memory_dir
        _parent = _os.path.dirname(_memory_dir.rstrip(_os.sep))
        _affect_dir = _os.path.join(_parent, "affect")
        _rel_dir = _os.path.join(_parent, "relationship")

        self.emotional_graph = EmotionalGraph(_affect_dir)
        self.relationship = RelationshipStore(_affect_dir)
        self.emotion_state = EmotionalState(_affect_dir)
        self.attunement = AttunementStore(_affect_dir)
        self.conflict = ConflictStore(_rel_dir)
        self.reflex = ReflexStore(_affect_dir)
        self.timeline = TemporalMemoryIndex(_memory_dir)
        self.narrative_arcs = NarrativeArcStore(_memory_dir)
        self.milestones = MilestoneManager(_rel_dir)
        self.soul_crystals = SoulCrystallizationStore(_rel_dir)
        self.couple_culture = CoupleCultureStore(_rel_dir)

        # Companion self-facts (things the companion revealed/improvised about
        # themselves so they never contradict their own past statements).
        self._companion_facts_path = _os.path.join(_memory_dir, "companion_facts.json")
        self._companion_facts_lock = threading.Lock()
        self._companion_facts: dict[str, str] = self._load_companion_facts()

    # ── Merged memories (local + global) ─────────────────────────────────────

    def _merged_memories(self) -> dict[str, str]:
        """Return local memories overlaid on global memories."""
        merged: dict[str, str] = {}
        if self._global_storage is not None:
            for k, v in self._global_storage.list_all().items():
                merged[f"[global] {k}"] = v
        merged.update(self.storage.list_all())
        return merged

    # ── Core operations ──────────────────────────────────────────────────────

    def remember(self, content: str, key: str | None = None) -> str:
        """Store *content* under *key* in local (group) memory.

        When a provider is attached (and consolidation isn't disabled), the
        write is first reconciled against similar existing memories so that
        contradictions get merged (UPDATE), retractions delete (DELETE), and
        duplicates are dropped (NOOP) instead of stacking under new keys.
        """
        if not key:
            raise ValueError("Key is required for memory storage.")

        if self._provider is not None and self._consolidation_enabled:
            from .consolidation import consolidate
            op = consolidate(key, content, self.storage.list_all(), self._provider)
            return self._apply_op(op)

        self.storage.set(key, content)
        return f"Memory stored: [{key}] = {content}"

    def _apply_op(self, op) -> str:
        """Apply a consolidation MemoryOp to local storage."""
        if op.op == "NOOP":
            return f"Memory unchanged: [{op.key}] already known."
        if op.op == "DELETE":
            self.storage.delete(op.key)
            return f"Memory removed: [{op.key}]"
        self.storage.set(op.key, op.value)
        verb = "updated" if op.op == "UPDATE" else "stored"
        return f"Memory {verb}: [{op.key}] = {op.value}"

    def recall(self, query: str, top_k: int = 10) -> str:
        """
        Retrieve memories relevant to *query*.

        Searches both local and global memories when global_memory_dir is set.

        - If query is empty / "*" / "all" → returns ALL memories (full dump).
        - Otherwise → runs hybrid BM25 (+ optional dense) retrieval and
          returns the top *top_k* most relevant entries.
        """
        all_memories = self._merged_memories()
        if not all_memories:
            return "No memories found."

        if query.strip().lower() in _DUMP_TRIGGERS:
            lines = [f"- {k}: {v}" for k, v in all_memories.items()]
            return "\n".join(lines)

        corpus = [
            {"source": k, "content": f"{k}: {v}"}
            for k, v in all_memories.items()
        ]

        retriever = HybridRetriever(
            provider=None,
            use_sparse=True,
            use_dense=self._use_dense,
            use_reranker=False,
        )
        retriever.fit(corpus)
        hits = retriever.retrieve(query, top_k=top_k)

        if not hits:
            logger.debug("[MemoryManager] No RAG hits for '%s', returning all.", query)
            lines = [f"- {k}: {v}" for k, v in all_memories.items()]
            return "(No close match found; showing all memories)\n" + "\n".join(lines)

        lines = [f"- {h['source']}: {h['content'].split(': ', 1)[-1]}" for h in hits]
        return "\n".join(lines)

    def forget(self, key: str) -> str:
        """Remove a memory entry by key from local memory."""
        if self.storage.get(key) is not None:
            self.storage.delete(key)
            return f"Forgot: {key}"
        return f"Nothing found for: {key}"

    def memory_get(self, path: str) -> str:
        """Read a specific file under the memory directory."""
        return self.storage.read_memory_file(path)

    def list_files(self) -> list[str]:
        """List all .md files in the memory directory."""
        return self.storage.list_memory_files()

    # ── Boot context (auto-injected at session start) ────────────────────────

    def boot_context(self, max_chars: int = 3000) -> str:
        """Build a concise memory snapshot to inject at session start.

        Includes:
        1. Curated long-term memory (MEMORY.md) — user profile entries first,
           then other entries, truncated to fit within the budget.
        2. Recent daily logs (today + yesterday) — trimmed to fit remaining budget.
        3. (Soul Mate) Emotional context summary, relationship state, milestone.
        """
        parts: list[str] = []

        index_content = self.storage.read_index()
        if index_content:
            parts.append("### INDEX (System Info)\n" + index_content)

        all_mem = self._merged_memories()
        used = sum(len(p) for p in parts)
        mem_budget = int((max_chars - used) * 0.6)  # slightly less to make room for affect context

        if all_mem:
            profile_keys = {"bot_name", "user_name", "user_profile",
                           "assistant_personality", "assistant_focus_area",
                           "assistant_tone", "assistant_domain",
                           "onboarding_completed"}
            profile = {k: v for k, v in all_mem.items() if k in profile_keys}
            other = {k: v for k, v in all_mem.items() if k not in profile_keys}

            lines: list[str] = []
            for k, v in profile.items():
                lines.append(f"- **{k}**: {v}")
            total_len = sum(len(ln) for ln in lines)

            for k, v in other.items():
                line = f"- **{k}**: {v}"
                if total_len + len(line) > mem_budget:
                    remaining = len(other) - (len(lines) - len(profile))
                    if remaining > 0:
                        lines.append(f"- …({remaining} more entries — use `recall()` to search)")
                    break
                lines.append(line)
                total_len += len(line)

            parts.append("### Long-Term Memory\n" + "\n".join(lines))

        # ── Soul Mate: affect context ──────────────────────────────────────
        try:
            affect_lines: list[str] = []
            eg_summary = self.emotional_graph.get_summary(max_events=3)
            if eg_summary and "No recent" not in eg_summary:
                affect_lines.append(eg_summary)

            from .. import lang as _lang
            is_cn = _lang.is_chinese()
            rel_label = "关系状态" if is_cn else "Relationship"
            age_label = "认识时间" if is_cn else "Time known"
            section_header = "### 情感上下文" if is_cn else "### Emotional Context"

            rel_summary = self.relationship.get_summary()
            if rel_summary:
                affect_lines.append(f"**{rel_label}**: {rel_summary}")

            days = self.milestones.get_relationship_age_str()
            affect_lines.append(f"**{age_label}**: {days}")

            # Check special day
            is_special, label = self.milestones.is_special_day()
            if is_special:
                affect_lines.append(f"✨ **{label}** ✨")

            if affect_lines:
                parts.append(section_header + "\n" + "\n".join(affect_lines))
        except Exception:
            logger.debug("Soul Mate affect context injection failed (non-fatal)", exc_info=True)

        # The daily logs were once injected here, but they leaked raw
        # per-event timestamps into the agent's context and confused its
        # sense of "now" (especially when timestamps were UTC while the
        # agent thought in local time). The curated long-term memory above
        # already carries the facts that matter; daily logs stay on disk
        # for audit and recall(), not for boot context.

        return "\n\n".join(parts) if parts else ""

    # ── INDEX.md — curated system/config info ───────────────────────────────

    def read_index(self) -> str:
        """Read the INDEX.md curated system info file."""
        return self.storage.read_index()

    def write_index(self, content: str) -> str:
        """Write the INDEX.md curated system info file."""
        return self.storage.write_index(content)

    # ── Companion self-facts (3.1) ───────────────────────────────────────────

    def _load_companion_facts(self) -> dict[str, str]:
        if not os.path.isfile(self._companion_facts_path):
            return {}
        try:
            with open(self._companion_facts_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if str(k).strip() and str(v).strip()}
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("[MemoryManager] Failed to load companion_facts.json: %s", exc)
        return {}

    def _save_companion_facts_unlocked(self) -> None:
        parent = os.path.dirname(self._companion_facts_path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".cf_", suffix=".tmp", dir=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._companion_facts, f, ensure_ascii=False, indent=2)
                f.flush()
            os.replace(tmp_path, self._companion_facts_path)
            tmp_path = None
        except OSError as exc:
            logger.warning("[MemoryManager] Failed to save companion_facts.json: %s", exc)
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def remember_companion_fact(self, key: str, value: str) -> str:
        """Persist a self-fact about the companion (overwrites on same key)."""
        k = (key or "").strip()
        v = (value or "").strip()
        if not k:
            raise ValueError("Key is required for companion fact storage.")
        with self._companion_facts_lock:
            self._companion_facts[k] = v
            self._save_companion_facts_unlocked()
        return f"Companion fact stored: [{k}] = {v}"

    def get_companion_fact(self, key: str) -> str | None:
        """Return a companion self-fact by key, or None."""
        with self._companion_facts_lock:
            return self._companion_facts.get(key)

    def list_companion_facts(self) -> dict[str, str]:
        """Return a copy of all stored companion self-facts."""
        with self._companion_facts_lock:
            return dict(self._companion_facts)

    def forget_companion_fact(self, key: str) -> bool:
        """Delete a companion self-fact by key. Returns True if removed."""
        with self._companion_facts_lock:
            if key not in self._companion_facts:
                return False
            del self._companion_facts[key]
            self._save_companion_facts_unlocked()
            return True

    # ── Ambient Snippet Recall & Full Read (3.2) ─────────────────────────────

    @staticmethod
    def _char_ngrams(text: str, n: int = 3) -> set[str]:
        cleaned = re.sub(r"\s+", "", (text or "").lower())
        if len(cleaned) < n:
            return {cleaned} if cleaned else set()
        return {cleaned[i : i + n] for i in range(len(cleaned) - n + 1)}

    def ambient_recall(
        self,
        query: str,
        *,
        top_k: int = 4,
        snippet_chars: int = 120,
    ) -> list[dict[str, object]]:
        """Retrieve short memory snippets (user + companion facts) for *query*."""
        q = (query or "").strip()
        if not q or top_k <= 0:
            return []

        candidates: list[dict[str, str]] = []
        for k, v in self._merged_memories().items():
            candidates.append({"id": k, "scope": "user", "value": str(v)})
        for k, v in self.list_companion_facts().items():
            candidates.append({"id": f"companion_fact:{k}", "scope": "companion", "value": str(v)})

        if not candidates:
            return []

        corpus = [
            {"source": c["id"], "scope": c["scope"], "value": c["value"], "content": f"{c['id']}: {c['value']}"}
            for c in candidates
        ]

        scored: dict[str, tuple[float, dict[str, str]]] = {}
        try:
            retriever = HybridRetriever(
                provider=None,
                use_sparse=True,
                use_dense=False,
                use_reranker=False,
            )
            retriever.fit(corpus)
            for h in retriever.retrieve(q, top_k=top_k * 2):
                scored[h["source"]] = (float(h.get("score", 1.0)), h)
        except Exception:
            pass

        # Thai-friendly substring / character trigram fallback for unspaced text
        q_grams = self._char_ngrams(q, n=3)
        q_words = [w for w in re.findall(r"\w+", q.lower()) if len(w) >= 2]
        for item in corpus:
            cid = item["source"]
            text_lower = item["content"].lower()
            bonus = 0.0
            for w in q_words:
                if len(w) >= 3 and w in text_lower:
                    bonus += 0.3
            if q_grams:
                c_grams = self._char_ngrams(item["value"] + " " + cid, n=3)
                overlap = len(q_grams & c_grams)
                if overlap >= 2:
                    bonus += overlap / max(len(q_grams), 1)
            if bonus > 0:
                prev_score = scored[cid][0] if cid in scored else 0.0
                scored[cid] = (prev_score + bonus, item)

        if not scored:
            return []

        ranked = sorted(scored.values(), key=lambda x: x[0], reverse=True)[:top_k]
        results: list[dict[str, object]] = []
        for _, item in ranked:
            val = item["value"]
            truncated = len(val) > snippet_chars
            snippet = (val[: snippet_chars - 1].rstrip() + "…") if truncated else val
            results.append({
                "id": item["source"],
                "scope": item["scope"],
                "snippet": snippet,
                "truncated": truncated,
            })
        return results

    def read_full_memory(self, key: str) -> str:
        """Return the full untruncated memory value for *key* (user or companion)."""
        k = (key or "").strip()
        if not k:
            return "Memory key is required."
        if k.startswith("companion_fact:"):
            sub = k[len("companion_fact:"):]
            val = self.get_companion_fact(sub)
            if val is not None:
                return f"[{k}]: {val}"
            return f"Memory key not found: {key}"

        all_mem = self._merged_memories()
        if k in all_mem:
            return f"[{k}]: {all_mem[k]}"
        comp_val = self.get_companion_fact(k)
        if comp_val is not None:
            return f"[companion_fact:{k}]: {comp_val}"
        return f"Memory key not found: {key}"

    # ── Helpers used by compaction ───────────────────────────────────────────

    def list_all(self) -> dict:
        """Return the raw {key: value} dict (local only, used by compaction)."""
        return self.storage.list_all()
