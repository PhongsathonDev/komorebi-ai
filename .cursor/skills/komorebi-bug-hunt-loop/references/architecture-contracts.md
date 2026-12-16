# Cross-Phase Architecture & Contract Audit Matrix (Pass 2)

Audit every item below against actual source call sites (not mocked unit tests). Record every confirmed breach in `docs/bug-hunt/BUG_LEDGER.md` with exact `file:line`.

---

## 1. Unified Post-Turn Sidecar (`ROADMAP.md` Rule 1)

**Files:** `herandhim/core/turn_sidecar.py`, `herandhim/core/agent.py` (`_update_affect`, `_do_affect_analysis`), `herandhim/core/memory/manager.py`

- [ ] **Single post-turn LLM call:** Verify NO feature fires a second post-turn LLM extraction call outside `TurnSidecar` on normal turns (check `emotional_graph.py`, `attunement.py`, `narrative_arcs.py`, `soul_crystallization.py`, `couple_culture.py`, `personal_dates.py`, `wishlist.py`).
- [ ] **Schema defensive parsing:** Inspect how `turn_sidecar.py` parses all 20+ JSON keys when the LLM returns malformed types (`null`, `[]` instead of `{}`, string `"2"` instead of `int 2`, missing nested keys, or markdown-fenced JSON):
  - `sentiment`, `intensity`, `topic`, `summary`, `follow_up`
  - `companion_facts` (Phase 3.1 — must normalize keys, avoid overwriting core `SOUL.md` facts destructively, and deduplicate)
  - `distress_target` (`"none" | "external" | "companion"` — Phase 4.2: `"external"` MUST increase `trust`/`intimacy` or preserve positively, never penalize like `"companion"`)
  - `conflict_signal`, `conflict_reason`, `conflict_severity` (0–3), `repair_signal` (Phase 5.2)
  - `companion_emotion` (Phase 5.1 — must validate against `_VALID_COMPANION_EMOTIONS`)
  - `confession_signal` (Phase 4.3 — milestone gate for `getting_close` → `dating`, rejected if still `just_met` or day-1 spam)
  - `arc_update`, `user_advice_given` (Phase 6.2 — companion personal mini-arcs & reciprocity)
  - `current_read`, `attunement_observations` (Phase 7.1 — `evidence_quote` MUST be an exact verbatim substring of the current user message; drop hallucinated quotes)
  - `narrative_arc` (Phase 7.2 — `open | update | close`, `user | relationship`)
  - `crystallization_candidate` (Phase 7.3 — queued for periodic review pass, not blindly dumped into Static Prefix every turn)
  - `micro_followup` (Phase 8.1 — persisted via `personal_dates.py` / `wishlist.py` with `check_in_after` timestamp)
  - `couple_culture` (Phase 8.2 — `inside_joke`, `user_nickname`, `companion_nickname`, `ritual`)
- [ ] **Background thread safety:** `_update_affect` submits `_do_affect_analysis` to `self._bg_executor` (`ThreadPoolExecutor(max_workers=2)`). Check for data races when two rapid turns mutate `RelationshipStore`, `EmotionalState`, `ConflictStore`, `AttunementStore`, or JSON/JSONL files concurrently, or when `contextvars` (tenant/timezone) fail to propagate into background threads!

---

## 2. Prompt Cache Static Prefix vs `[[VOLATILE]]` Tail (`ROADMAP.md` Rule 2)

**Files:** `herandhim/core/agent.py` (`_init_system_prompt`, `_refresh_static_system_prompt`, `_build_volatile_context`, `_apply_volatile_budget`, `_get_pruned_messages`), `herandhim/core/llm/routing.py`

- [ ] **Zero per-turn drift in Static Prefix:** Verify `messages[0]` (system prompt static prefix) contains ONLY stable identity (`SOUL.md`, `persona.md`, `PROFILE.md`, `TOOLS.md`, top `SoulCrystallization` highlights). Current clock time, `BodyState`, `EmotionalState`, `CurrentRead`, `LifeSim` slot, `Ambient Snippet Recall`, `NarrativeArcs`, `Reflex` diary, and `CoupleCulture` active hints MUST live exclusively in `[[VOLATILE]]`.
- [ ] **Active-only volatile injection & hard budget:** Verify `_build_volatile_context` skips empty/inactive blocks (e.g., no pending reflex diary, no active conflict, no open narrative arc) and `_apply_volatile_budget` enforces the character/token cap deterministically by priority without crashing on tuple unpacking or cutting mid-surrogate/tag.
- [ ] **Pending ack flags on failure:** Look at `self._pending_diary_ts`, `self._pending_attunement_ids`, `self._pending_celebrated_arc_ids`, `self._pending_joke_ids` set during `_build_volatile_context` and consumed in `_finalize_reply`. Verify what happens if an LLM call raises an exception or runs a multi-round tool loop (where `_build_volatile_context` runs multiple times before `_finalize_reply`) — are IDs lost or prematurely marked delivered?
- [ ] **Vision-Routing Quota Guard (`3.4`):** Verify `RoutingProvider` routes to Gemini Vision ONLY when the **latest** turn carries an image attachment, and collapses older historical `image_url` blocks into text summaries (`[รูปภาพที่ส่งก่อนหน้า: ...]`) so subsequent text turns immediately return to the primary text LLM.
- [ ] **`chat()` vs `chat_stream()` parity:** Diff `Agent.chat()` (`agent.py:2729`) against `Agent.chat_stream()` (`agent.py:2907`). Both MUST apply quota checks, `_record_return_from_silence`, `proactive_state.record_user_activity`, `_safety_guard`, tool-round cap fallback, `_finalize_reply` (`clean_thai_ai_slop`, `record_say_vs_do`, pending flags, `_update_affect`), and idle-only compaction (`3.3`).

---

## 3. Unified Proactive Gate (`ROADMAP.md` Rule 3)

**Files:** `herandhim/scheduler/proactive.py`, `herandhim/core/proactive_state.py`, `herandhim/scheduler/cron.py`, `herandhim/scheduler/selfie_task.py`, `herandhim/scheduler/wishlist.py`, `herandhim/core/personal_dates.py`, `herandhim/core/thought_of_you.py`, `herandhim/core/co_experience.py`, `herandhim/core/life_sim.py`

- [ ] **No direct push bypasses:** Every proactive initiator MUST enqueue or evaluate through `ProactiveCandidate` + `evaluate_hard_gates` (and `select_best_candidate_d_reflection` when enabled):
  1. Time-slot greetings / daily check-ins
  2. Busy-mode delayed callbacks (`6.1`)
  3. Companion mini-arc reciprocity updates (`6.2`)
  4. Micro follow-ups (`8.1` — `personal_dates` & `wishlist`)
  5. Couple rituals (`8.2` — `couple_culture`)
  6. Co-experience focus/study buddy check-ins & pinned photo throwbacks (`8.3`)
  7. Thought-of-you shares & emotional Thai voice surprises (`8.4`)
  8. Check legacy `_maybe_send_wish`, `_maybe_send_selfie`, `SelfieScheduler`, and `CronScheduler._run_job` for direct `line_bot` / `telegram_bot` sends that bypass quiet hours, companion `sleeping`/`busy` availability, `ignore_streak` backoff, or `line_monthly_push_cap`!
- [ ] **LINE Push Quota enforcement:** Every outbound LINE Push (text, photo, sticker, audio/voice surprise, delayed busy callback, or fallback when `replyToken` expires) MUST check and increment the monthly LINE Push counter.

---

## 4. Priority Override Hierarchy (`ROADMAP.md` Rule 4)

Verify the exact precedence order when states collide:
`Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2) > Busy/Sleeping Mode (6.1)`

- [ ] **Crisis Safety (`safety.py`):** Preempts LLM call, conflict triggers, busy delay, human-imperfection typos, and playful stickers. Returns Thai helplines (`1323`, `02-113-6789`) when Thai is active or input is Thai.
- [ ] **First-Meet (`first_meet.py`) & `just_met` stage (`4.3`):** Never triggers jealousy/partner-style conflict (`5.2`), never delays reply due to Busy Mode (`6.1`), and rejects day-1 dating confessions gracefully without advancing to `dating`.
- [ ] **User High Distress (`4.2`):** Suppresses active conflict pouting (`5.2`), overrides Busy/Sleeping delay (`6.1`), and blocks inappropriate playful inside-joke/slang injections.
- [ ] **Active Conflict Repair (`5.2`):** When user is apologizing/making up (`repair_signal` or active tension repair), overrides Busy Mode delay (`6.1`) so the companion does not ghost an apology.

---

## 5. Storage Reuse, Windows File Safety & Session Isolation (`ROADMAP.md` Rule 5)

- [ ] **No duplicate stores (`Rule 5`):** Confirm Phase 8 extends `personal_dates.py`, `wishlist.py`, and `photo_album.py` (`pinned: true` exempted from 30-day `retention_days` pruning in `storage prune` and `photo_album` cleanup!) without orphaned shadow JSON files.
- [ ] **Dynamic `HERANDHIM_HOME` resolution:** Grep `herandhim/` for module-level constants caching `config.HERANDHIM_HOME` or `Path.home() / ".herandhim"` at import time. Paths MUST resolve via functions at call time so `verify-komorebi` isolated runs and `pytest` `monkeypatch.setenv("HERANDHIM_HOME", ...)` never leak across tests or pollute `~/.herandhim/`.
- [ ] **Windows atomic write & JSONL resilience (`jsonl_utils.py`):** On Windows, `os.replace(tmp, target)` raises `PermissionError` if another thread has `target` open, or fails if parent directories don't exist yet. Check locking/retry handling and corrupt-line skipping across all JSONL/JSON stores.
- [ ] **Cross-channel session & context consistency:** Compare `web/app.py` (`_get_agent`, `_session_id_for_current_user`) vs `server.py` (`SessionManager` for `line:{user_id}` and `tg:{chat_id}`). Check whether companion state (`RelationshipStore`, `EmotionalState`, `ConflictStore`, `LifeSim`, `CoupleCulture`) is unintentionally split or overwritten when `per_group_isolation` is off vs on.
