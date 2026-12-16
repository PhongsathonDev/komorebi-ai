# Komorebi AI — Post-Roadmap Multi-Phase Bug-Hunt & Stabilization Plan

> **For agentic workers:** REQUIRED SUB-SKILLS: Load `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md`, `systematic-debugging`, `.cursor/skills/verify-komorebi/SKILL.md`, and `verification-before-completion` before executing any phase in this plan. Steps use checkbox (`- [ ]`) syntax for tracking, and cross-round findings MUST be persisted in `docs/bug-hunt/BUG_LEDGER.md`.

**Goal:** Systematically uncover, root-cause, fix, and regression-test all cross-phase bugs, runtime wiring gaps, async/concurrency hazards, and UI/API mismatches across Phases 1–8 of Komorebi AI until a full 5-pass sweep converges with 0 `Critical`/`High` findings.

**Architecture:** Because Komorebi AI concentrates ~25,000+ lines of logic across large monoliths (`index.html` 4,257L, `agent.py` 3,086L, `onboard.py` 2,840L, `app.py` 1,813L, `proactive.py` 1,735L, `line_bot.py` 1,298L), a single AI session cannot deeply audit and fix every layer without context exhaustion. Work is partitioned into **6 sequential Phases (6+ Rounds)** sharing a persistent state file (`docs/bug-hunt/BUG_LEDGER.md`), culminating in a repeatable End-to-End Convergence Sweep (Phase 6).

**Tech Stack:** Python 3.10+ (`.venv`), FastAPI + Uvicorn + WebSockets, APScheduler (`AsyncIOScheduler`), LINE Messaging API & Telegram Bot, Single-file Tailwind/JS Dashboard (`index.html`), `pytest`, `ruff`, `verify-komorebi` isolated harness (`control_komorebi.py`), Browser MCP / Playwright.

**Spec:** `ROADMAP.md` (Phases 1.1–8.4 and Core Architectural Rules 1–5) + `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md`.

---

## Global Constraints

- **Python & Tooling Path:** Always execute via `.\.venv\Scripts\python.exe` on Windows (`pytest tests/ -v --tb=short`, `ruff check herandhim/ tests/`, `compileall -q herandhim tests`). Never rely on `unittest discover` (which skips/errors on 13 `pytest` files).
- **Home Directory Isolation:** Never touch the user's real `~/.herandhim/`. All runtime API, CLI, WebSocket, LINE webhook, and Browser tests MUST run against isolated `HERANDHIM_HOME` instances created via `.cursor/skills/verify-komorebi/scripts/control_komorebi.py` and torn down via `cleanup`.
- **5 Core Architectural Rules (`ROADMAP.md`):**
  1. **Unified Post-Turn Sidecar:** Single post-turn LLM extraction in `herandhim/core/turn_sidecar.py`; zero extra post-turn LLM calls.
  2. **Prompt Cache & Token Budget:** Static identity only in `messages[0]` Static Prefix; per-turn state only in `[[VOLATILE]]` with active-only injection and hard budget cap.
  3. **Unified Proactive Gate:** Every proactive initiator (Rituals, Micro Follow-ups, Photo Throwback, Thought-of-You, Co-Experience, Busy Callback, Wishes) MUST pass through `ProactiveCandidate` queue + `evaluate_hard_gates` + LINE Push quota guard.
  4. **Priority Override:** `Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2) > Busy/Sleeping Mode (6.1)`.
  5. **No Duplicate Stores:** Reuse `personal_dates.py`, `wishlist.py`, and `photo_album.py` (`pinned: true` exempt from 30-day pruning).
- **Fix Discipline:** Root cause first (`systematic-debugging`) → failing regression test in `tests/` → minimal fix → full `pytest` + `ruff` green → update `docs/bug-hunt/BUG_LEDGER.md` → atomic `git commit`. Never mask bugs with bare `except Exception: pass` or by deleting/weakening existing tests.

## Review Focus (Top 5 Uncovered Failure Classes to Pin with Tests)

1. **Malformed / Partial LLM JSON from `TurnSidecar` (`Phase 2`):** LLM returns `null`, `[]` instead of `{}` for `narrative_arc` / `micro_followup` / `couple_culture`, string `"2"` for `conflict_severity`, or non-verbatim `evidence_quote` in `attunement_observations` — sidecar must sanitize without dropping valid sibling signals or crashing background worker threads.
2. **Concurrent Background Sidecar & Rapid Multi-Turn Races on Windows (`Phase 2 & 3`):** Two back-to-back chat turns run `_do_affect_analysis` concurrently in `ThreadPoolExecutor(max_workers=2)` while `AsyncIOScheduler` ticks — atomic file writes (`os.replace`) on Windows and in-memory store reloads must not throw `PermissionError` or overwrite each other's updates.
3. **LINE `replyToken` Expiry & Push Quota Fallback (`Phase 4`):** When inbound text/image debounce + slow LLM tool execution exceeds LINE's `replyToken` validity (~30–60s) or Reply API fails, fallback to Push API must check `line_monthly_push_cap()` rather than silently dropping the reply or leaking uncounted pushes.
4. **Cross-Channel State Split Between Web `/ws/chat` and LINE/Telegram (`Phase 4`):** `web/app.py` caches its own `Agent` (`_get_agent()`) while `server.py` uses `SessionManager` (`line:{uid}`, `tg:{cid}`) — switching between Web Dashboard and LINE must not split or clobber `SOUL.md`, `RelationshipStore`, `EmotionalState`, or `CoupleCulture`.
5. **Dashboard Config Save & Sanctum Status Drift (`Phase 5`):** Saving settings in `#tab-settings` (`POST /api/config`) must preserve and validate all Phase 3–8 keys (`voiceSurprise.*`, `channels.line.textDebounceSec/burstMode`, `web.*`, `life.*`, `relationship.*`), and `GET /api/sanctum/status` must reflect real 4-stage `RelationshipStore` + `LifeSim` state rather than legacy disconnected formulas.

---

## คู่มือสำหรับผู้สั่งรัน (วิธีแบ่งรอบสั่ง AI อีกตัว)

ไม่ต้องสั่งรันทั้งหมดในแชทเดียว ให้เปิด **New Chat / Session ใหม่ต่อ 1 เฟส** แล้วก๊อปปี้ **Prompt ประจำรอบ** ในแต่ละหัวข้อด้านล่างไปวางได้เลย:

1. **รอบที่ 1 (Phase 1):** ปลดล็อก `pytest` + `ruff` ใน `.venv` และเคลียร์เทสต์เก่า 13 ไฟล์ + เทสต์ใหม่รวม 29 ไฟล์ให้เขียว 100%
2. **รอบที่ 2 (Phase 2):** ไล่บัคสมองหลัก `agent.py`, `turn_sidecar.py`, Prompt Cache/`[[VOLATILE]]`, ความสัมพันธ์ 4 ขั้น, อารมณ์/งอน-ง้อ, และความจำ (Phase 1, 3, 4, 5, 7)
3. **รอบที่ 3 (Phase 3):** ไล่บัคตารางชีวิต `life_sim.py`, ระบบทักก่อน `proactive.py`, คิว Candidate/Hard Gates, งานเบื้องหลัง `cron.py`/`server.py` และ Race Condition บน Windows (Phase 6, 8)
4. **รอบที่ 4 (Phase 4):** ไล่บัคการต่อเชื่อม Runtime จริงข้ามช่องทาง — LINE Webhook, WebSocket `/ws/chat`, Voice/Sticker/Photo, CLI `doctor` & Windows Service โดยรันผ่าน `control_komorebi.py`
5. **รอบที่ 5 (Phase 5):** ไล่บัคหน้าบ้าน `index.html` (4,257 บรรทัด) ↔ `app.py` / `sanctum_api.py` และเปิด Browser จริงกดเช็กครบ 7 แท็บ
6. **รอบที่ 6+ (Phase 6 — Convergence Loop):** รันสแกนซ้ำครบ 5 ด่านแบบ End-to-End **วนซ้ำรอบละ 1 Session จนกว่ารอบล่าสุดจะเจอบัค `Critical` และ `High` = 0 ตัว**

> **กติกาการซ้ำรอบย่อย:** หากในเฟส 2–5 รอบใด AI เจอบัคระดับ `Critical`/`High` เกิน 4 ตัวในรอบเดียว แนะนำให้เปิดแชทใหม่สั่งรัน Prompt ของเฟสเดิมซ้ำอีก 1 รอบสั้นๆ เพื่อเช็กว่าโค้ดที่เพิ่งแก้ไม่ไปทำจุดข้างเคียงพัง ก่อนขยับไปเฟสถัดไป

---

## Phase 1 (Round 1): Toolchain Unlock, 29-File Baseline & Legacy Regression Sweep

**Files:**
- Inspect/Environment: `.venv`, `pyproject.toml`, `.github/workflows/ci.yml`
- Inspect/Test: All 29 files under `tests/test_*.py`
- Update: `docs/bug-hunt/BUG_LEDGER.md` (`SEAM-01` + Phase 1 row)
- Modify: Any `herandhim/**/*.py` modules whose real bugs are exposed by `ruff` or the 13 previously unexecuted `pytest` suites

**Interfaces:**
- Consumes: Clean git HEAD (`e9e8ac3` or latest)
- Produces: Working `.venv` with `pytest` + `ruff`, 100% passing 29-file test baseline, 0 `ruff` errors, updated `docs/bug-hunt/BUG_LEDGER.md`

- [ ] **Step 1: Read skill & ledger, then install `pytest` and `ruff` into `.venv`**

Run:
```powershell
.\.venv\Scripts\python.exe -m pip install pytest ruff
.\.venv\Scripts\python.exe -m pytest --version
.\.venv\Scripts\python.exe -m ruff --version
```
Expected: Both `pytest` and `ruff` report versions cleanly from `.venv`.

- [ ] **Step 2: Capture raw static, lint, and full 29-file pytest baseline**

Run:
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: All 29 test files collect (0 `ModuleNotFoundError: pytest`). Record every failing test, warning, and `ruff` error (`F821`, `F811`, `F401`, `E*`, `W*`, `I*`) into `docs/bug-hunt/BUG_LEDGER.md` before editing any code.

- [ ] **Step 3: Audit `HERANDHIM_HOME` import-time caching across modules**

Grep for module-level `HERANDHIM_HOME` or `Path.home()` assignments across `herandhim/` that freeze paths at import time and cause cross-test state pollution when tests monkeypatch `HERANDHIM_HOME`. Convert any frozen module-level state paths to call-time helpers and add a test proving switching `HERANDHIM_HOME` mid-process isolates reads/writes.

- [ ] **Step 4: Root-cause and fix all `ruff` defects and `pytest` failures (`SEAM-01`)**

Follow `systematic-debugging` for every failure. Never delete or weaken legacy assertions in `test_companion.py`, `test_companion_behavior.py`, `test_web_access.py`, `test_memory_consolidation.py`, `test_skills.py`, `test_soul.py`, `test_single_machine.py`, `test_stt_provider.py`, `test_tts_provider.py`, `test_vision_provider.py`, `test_voice_reply.py`, `test_comfy_identity.py`, `test_docker_entrypoint.py` unless the roadmap intentionally changed a default (e.g., Phase 4.3 `just_met` starting score vs old `50.0` — verify against `ROADMAP.md` 4.1/4.3 before adjusting any test expectation, and document why in `BUG_LEDGER.md`).

- [ ] **Step 5: Verify full green gate, update `BUG_LEDGER.md`, and commit**

Run:
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: `compileall` exit 0, `ruff check herandhim/` 0 errors, `pytest tests/` 100% pass across all 29 files. Update Phase 1 status & `SEAM-01` in `docs/bug-hunt/BUG_LEDGER.md`, then commit:
```powershell
git add -A
git commit -m "fix(baseline): unlock pytest/ruff suite and resolve Phase 1 baseline regressions"
```

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 1 (Phase 1)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md` ร่วมกับแผนใน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md` โดยรอบนี้ให้ทำเฉพาะ **Phase 1 (Round 1): Toolchain Unlock, 29-File Baseline & Legacy Regression Sweep** เท่านั้น:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` ก่อนเริ่ม
2. ติดตั้ง `pytest` และ `ruff` ลงใน `.venv` แล้วรัน `compileall`, `ruff check herandhim/`, และ `pytest tests/ -v --tb=short` ให้ครบทั้ง 29 ไฟล์เทสต์
3. บันทึกทุก failure / lint bug / `SEAM-01` และจุดที่ cache `HERANDHIM_HOME` ตอน import ลง `docs/bug-hunt/BUG_LEDGER.md`
4. ใช้ `systematic-debugging` หา root cause แล้วแก้โค้ดจริงจนทั้ง `ruff check herandhim/` และ `pytest tests/` ผ่านครบ 100% ทุกไฟล์ (ห้ามลบเทสต์เก่าทิ้งเพื่อเอาเขียว)
5. อัปเดต `docs/bug-hunt/BUG_LEDGER.md` สรุปผลรอบที่ 1 แล้ว `git commit`
```

---

## Phase 2 (Round 2): Core Turn Loop, Unified Sidecar, Prompt Cache/`[[VOLATILE]]` & Memory Contracts

**Files:**
- Inspect/Modify: `herandhim/core/agent.py`, `herandhim/core/turn_sidecar.py`, `herandhim/core/llm/routing.py`, `herandhim/core/compaction.py`, `herandhim/core/thai_style.py`, `herandhim/core/say_vs_do.py`, `herandhim/core/safety.py`, `herandhim/core/first_meet.py`, `herandhim/core/emotion_state.py`, `herandhim/core/body_state.py`, `herandhim/core/reflex.py`, `herandhim/core/attunement.py`, `herandhim/core/lang.py`, `herandhim/core/memory/*.py`
- Test: `tests/test_bug_hunt_core_contracts.py` (create for new cross-module integration & regression tests) + existing `tests/test_phase3_*.py`, `tests/test_phase4_*.py`, `tests/test_phase5_*.py`, `tests/test_phase7_*.py`
- Update: `docs/bug-hunt/BUG_LEDGER.md` (`SEAM-02`, `SEAM-03` + Phase 2 row)

**Interfaces:**
- Consumes: Green Phase 1 test suite + `.cursor/skills/komorebi-bug-hunt-loop/references/architecture-contracts.md` (Sections 1, 2, 4)
- Produces: Hardened `Agent.chat()` / `Agent.chat_stream()` parity, race-free `TurnSidecar` background persistence, verified Static vs `[[VOLATILE]]` prompt cache boundary, and integration tests covering Review Focus #1 & #2

- [ ] **Step 1: Audit `TurnSidecar` schema parsing, downstream dispatch & thread safety (`Rule 1` & `SEAM-02`)**

Trace `turn_sidecar.py` → `agent.py:_do_affect_analysis` → `MemoryManager` stores for all 20+ keys:
- Verify malformed LLM outputs (`null`, `[]` vs `{}`, string numbers, fenced JSON, non-verbatim `attunement_observations.evidence_quote`) never crash `_do_affect_analysis` or discard valid sibling fields.
- Verify `contextvars` propagation into `self._bg_executor` worker threads and thread-lock protection when two rapid turns write to `RelationshipStore`, `EmotionalState`, `ConflictStore`, `AttunementStore`, `NarrativeArcs`, `SoulCrystallization`, `PersonalDates`, `Wishlist`, and `CoupleCulture`.
- Verify zero hidden extra post-turn LLM calls exist outside `TurnSidecar`.

- [ ] **Step 2: Audit Static Prefix vs `[[VOLATILE]]` budget & pending ack flags (`Rule 2`)**

Inspect `_init_system_prompt`, `_refresh_static_system_prompt`, `_build_volatile_context`, `_apply_volatile_budget`, and `_finalize_reply`:
- Confirm `messages[0]` has zero per-turn clock/emotion/activity drift.
- Confirm `_pending_diary_ts`, `_pending_attunement_ids`, `_pending_celebrated_arc_ids`, and `_pending_joke_ids` are not wiped or double-marked across multi-round tool calls or LLM exceptions.
- Confirm `RoutingProvider` (`3.4`) routes to Vision ONLY when the latest message contains an image and collapses prior turn images to text placeholders.

- [ ] **Step 3: Audit `chat()` vs `chat_stream()` parity, Thai language activation & Priority Override (`Rule 4` & `SEAM-03`)**

- Compare `Agent.chat()` and `Agent.chat_stream()` line-by-line (safety guard, quota, return-from-silence, tool timeout handling, `clean_thai_ai_slop`, `record_say_vs_do`, streaming vs cleaned final text on WebSocket).
- Verify onboarding (`onboard.py` and `POST /api/setup/companion`) persists `agent.language = "th"` so `core/lang.py:is_thai()` and `_finalize_reply` actually activate in Thai setups!
- Verify Priority Override order: `Crisis Safety (1.6) > First-Meet (4.4) > User High Distress (4.2) > Active Conflict Repair (5.2) > Busy Mode (6.1)`, plus `distress_target="external"` boosting `trust`/`intimacy` (`4.2`) and `getting_close → dating` milestone gate (`4.3`).

- [ ] **Step 4: Write failing integration tests in `tests/test_bug_hunt_core_contracts.py` & fix all bugs**

Write real multi-turn `Agent` integration tests (using a deterministic fake `LLMProvider`, NOT mocking internal `Agent` methods!) covering every bug found plus Review Focus #1 (malformed sidecar JSON types) and Review Focus #2 (concurrent `_do_affect_analysis` thread safety). Run tests to watch them fail, apply minimal root-cause fixes, and re-run until green.

- [ ] **Step 5: Run full verification gate, update `BUG_LEDGER.md`, and commit**

Run:
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: 100% pass, 0 ruff errors. Update `SEAM-02`, `SEAM-03`, and Phase 2 row in `docs/bug-hunt/BUG_LEDGER.md`, then commit:
```powershell
git add -A
git commit -m "fix(core): harden turn sidecar concurrency, prompt volatile budget, and chat stream parity"
```

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 2 (Phase 2)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md` และเช็กลิสต์ใน `.cursor/skills/komorebi-bug-hunt-loop/references/architecture-contracts.md` ร่วมกับแผน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md` โดยรอบนี้ให้ทำเฉพาะ **Phase 2 (Round 2): Core Turn Loop, Unified Sidecar, Prompt Cache/[[VOLATILE]] & Memory Contracts**:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` เช็กสถานะต่อจากรอบที่ 1 และตรวจเจาะลึก `SEAM-02` กับ `SEAM-03`
2. ไล่โค้ดจริง (ไม่พึ่ง Mock) ใน `agent.py`, `turn_sidecar.py`, `routing.py`, `lang.py`, `onboard.py`, `companion.py` และโมดูลภายใต้ `herandhim/core/` + `herandhim/core/memory/` ตาม Step 1–3 ของ Phase 2
3. ทุกบัคที่เจอให้บันทึกลง `BUG_LEDGER.md` เขียน integration/regression test ใน `tests/test_bug_hunt_core_contracts.py` ให้แดงก่อนแก้ (ตาม `systematic-debugging`) แล้วแก้ที่ต้นตอ
4. รัน `compileall`, `ruff check herandhim/ tests/`, และ `pytest tests/ -v --tb=short` ให้ผ่าน 100% อัปเดต `BUG_LEDGER.md` แล้ว `git commit`
```

---

## Phase 3 (Round 3): Life Simulation, Smart Proactive Pipeline, Schedulers & Windows File Safety

**Files:**
- Inspect/Modify: `herandhim/scheduler/proactive.py`, `herandhim/core/proactive_state.py`, `herandhim/scheduler/planner.py`, `herandhim/core/life_sim.py`, `herandhim/core/life_world.py`, `herandhim/scheduler/cron.py`, `herandhim/scheduler/selfie_task.py`, `herandhim/scheduler/overnight.py`, `herandhim/scheduler/wishlist.py`, `herandhim/core/personal_dates.py`, `herandhim/core/co_experience.py`, `herandhim/core/thought_of_you.py`, `herandhim/core/image_gen/photo_album.py`, `herandhim/core/storage.py`, `herandhim/core/jsonl_utils.py`, `herandhim/server.py`
- Test: `tests/test_bug_hunt_proactive_schedulers.py` + `tests/test_phase6_*.py`, `tests/test_phase8_*.py`
- Update: `docs/bug-hunt/BUG_LEDGER.md` (`SEAM-04`, `SEAM-05` + Phase 3 row)

**Interfaces:**
- Consumes: Hardened Core Agent from Phase 2 + `.cursor/skills/komorebi-bug-hunt-loop/references/architecture-contracts.md` (Sections 3, 4, 5)
- Produces: Guaranteed single-gate proactive pipeline (zero push leaks), pinned photo preservation across all pruners, Windows-safe atomic JSON/JSONL persistence, and race-free scheduler jobs

- [ ] **Step 1: Audit all proactive producers against Unified Proactive Gate (`Rule 3` & `SEAM-04`)**

Trace every background job and timer in `proactive.py`, `cron.py`, `selfie_task.py`, `life_sim.py`, `wishlist.py`, `personal_dates.py`, `couple_culture.py`, `co_experience.py`, and `thought_of_you.py`:
- Verify NO producer sends direct Telegram/LINE pushes bypassing `evaluate_hard_gates` (quiet hours, rolling 24h cap, min gap, `ignore_streak` backoff, companion `sleeping`/`busy` state, relationship stage tone) or `line_monthly_push_cap()`.
- Check legacy methods (`_maybe_send_wish`, `_maybe_send_selfie`, `SelfieScheduler`, `CronScheduler._run_job`, busy-mode delayed callback) and wire or gate any bypasses.
- Verify `select_best_candidate_d_reflection` gracefully falls back when LLM returns invalid candidate IDs and properly saves/prunes expired drafts in `_drafts_path()`.

- [ ] **Step 2: Audit Life Simulation, Busy Mode Priority Override & Timezone Consistency (`6.1`–`6.2`)**

- Verify `planner.py` + `life_sim.py` (`today_plan.json` + `today_plan.md`) handle midnight rollover, missing/corrupt plan JSON, and timezone alignment (`timectx` / `server._detect_local_timezone()`) without off-by-UTC errors.
- Verify `side_cast.json` and Personal Mini-Arcs (`life_world.py`) persist across daily plan regenerations without resetting every morning.
- Confirm Busy/Sleeping Mode delayed callback cancels or yields immediately when `Crisis`, `First-Meet`, `User High Distress`, or `Active Conflict Repair` occurs.

- [ ] **Step 3: Audit Shared Storage Reuse, Pinned Photo Protection & Windows File Locking (`Rule 5` & `SEAM-05`)**

- Verify `photo_album.py` AND `herandhim/core/storage.py` (`storage prune`) both exempt `pinned: true` photos from `retention_days` deletion (`SEAM-05`).
- Inspect `jsonl_utils.py` and `_atomic_write_json` helpers across `proactive.py`, `life_sim.py`, `couple_culture.py`, `attunement.py`, `narrative_arcs.py`, `soul_crystallization.py` for Windows `os.replace` `PermissionError` retry handling and `encoding="utf-8"` enforcement (preventing Thai mojibake/`cp874` crashes on Windows!).

- [ ] **Step 4: Audit `server.py` scheduler registration & hot-reload (`reload_runtime_settings`)**

Trace `_ensure_runtime` and `reload_runtime_settings` in `server.py`: verify `register_idle_compaction`, `register_reflex_check`, `register_overnight_consolidation`, `register_daily_planner`, `ProactiveMessenger.register`, and `CronScheduler.schedule_co_experience_checkin` do not duplicate jobs on hot-reload (`replace_existing=True`) or raise sync/async coroutine mismatches inside `AsyncIOScheduler`.

- [ ] **Step 5: Write regression tests in `tests/test_bug_hunt_proactive_schedulers.py`, verify full gate, update ledger & commit**

Run:
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: 100% pass, 0 ruff errors. Update `SEAM-04`, `SEAM-05`, and Phase 3 row in `docs/bug-hunt/BUG_LEDGER.md`, then commit:
```powershell
git add -A
git commit -m "fix(scheduler): enforce unified proactive gates, windows utf8/atomic writes, and pinned photo retention"
```

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 3 (Phase 3)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md` และ `.cursor/skills/komorebi-bug-hunt-loop/references/architecture-contracts.md` ร่วมกับแผน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md` โดยรอบนี้ให้ทำเฉพาะ **Phase 3 (Round 3): Life Simulation, Smart Proactive Pipeline, Schedulers & Windows File Safety**:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` และตรวจเจาะลึก `SEAM-04` กับ `SEAM-05`
2. ไล่ตรวจ `proactive.py`, `proactive_state.py`, `planner.py`, `life_sim.py`, `life_world.py`, `cron.py`, `selfie_task.py`, `server.py`, `photo_album.py`, `storage.py`, `jsonl_utils.py` และโมดูล Phase 8 (`personal_dates.py`, `wishlist.py`, `couple_culture.py`, `co_experience.py`, `thought_of_you.py`) ตาม Step 1–4 ของ Phase 3 (เน้นเรื่อง Windows UTF-8 / `os.replace` lock, timezone, และการบังคับผ่าน Unified Proactive Gate + LINE Push Quota ทุกจุด)
3. บันทึกบัคลง `BUG_LEDGER.md` เขียน failing regression tests ใน `tests/test_bug_hunt_proactive_schedulers.py` แล้วแก้ที่ต้นตอตาม `systematic-debugging`
4. รัน `compileall`, `ruff check herandhim/ tests/`, และ `pytest tests/ -v --tb=short` ให้ผ่าน 100% อัปเดต `BUG_LEDGER.md` แล้ว `git commit`
```

---

## Phase 4 (Round 4): Multi-Channel Runtime Wiring — LINE Bot, WebSocket `/ws/chat`, CLI & Windows Service

**Files:**
- Inspect/Modify: `herandhim/channels/line_bot.py`, `herandhim/channels/telegram_bot.py`, `herandhim/web/app.py` (`/webhook/line`, `/media/line/{token}`, `/ws/chat`, `/api/chat/*`), `herandhim/session_manager.py`, `herandhim/core/persistent_agent.py`, `herandhim/core/tts.py`, `herandhim/core/stt.py`, `herandhim/doctor.py`, `herandhim/windows_service.py`, `herandhim/daemon.py`, `herandhim/main.py`
- Test: `tests/test_bug_hunt_channels_runtime.py` + isolated live driving via `.cursor/skills/verify-komorebi/scripts/control_komorebi.py`
- Update: `docs/bug-hunt/BUG_LEDGER.md` (`SEAM-06` + Phase 4 row)

**Interfaces:**
- Consumes: Phases 1–3 fixes + `.cursor/skills/verify-komorebi/SKILL.md` + `.cursor/skills/komorebi-bug-hunt-loop/references/runtime-and-ui-matrix.md` (Pass 3)
- Produces: Verified cross-channel state consistency, hardened LINE webhook/debounce/quota/voice/sticker delivery, verified CLI (`doctor`, `storage`, `service`), and `.verification-evidence/phase4/` proof artifacts

- [ ] **Step 1: Audit cross-channel session & store sharing (`SEAM-06` / Review Focus #4)**

Compare `web/app.py:_get_agent()` (`_session_id_for_current_user()`) against `server.py:_make_agent_factory()` (`SessionManager` with `line:{user_id}` and `tg:{chat_id}`):
- Verify that companion-wide stores (`SOUL.md`, `persona.md`, `RelationshipStore`, `EmotionalState`, `ConflictStore`, `LifeSim`, `LifeWorld`, `CoupleCulture`, `SoulCrystallization`) resolve to the same companion context directory when `per_group_isolation()` is `False` (default single-user companion mode), and check whether in-memory caches go stale when Web Chat and LINE both run in the same daemon process!
- Verify `_reload_agent_identity()` and `_api_config_save` update active `SessionManager` agents (LINE/Telegram), not only Web `app.py`'s `_get_agent()`.

- [ ] **Step 2: Audit LINE Channel (`line_bot.py`) debounce, `replyToken` expiry, stickers & Thai TTS voice (`Review Focus #3`)**

Inspect `herandhim/channels/line_bot.py` and `herandhim/core/tts.py`:
- Inbound text & image debounce (`3.5`): verify concurrent burst messages from the same user coalesce cleanly into one LLM turn using the latest valid `replyToken`, and if `replyToken` expires or Reply API returns `400 Invalid reply token`, fallback to Push API respects `line_monthly_push_cap()`.
- Outbound burst pacing (`quota_saver` vs `realistic`), `first_meet` Quick Reply items (LINE max 13 items, label ≤20 chars!), LINE Sticker sending (`6.1` valid packageId/stickerId pairs), and Emotional Thai Voice Surprise (`8.4` — valid M4A/AAC or supported audio format, accurate `duration` > 0 ms in LINE `audio` payload, and secure `/media/line/{token}` HTTPS serving without path traversal).

- [ ] **Step 3: Drive isolated runtime instance via `control_komorebi.py` (Pass 3 Matrix)**

Launch an isolated instance (`--run-id phase4`), verify `doctor`, and execute the full **Pass 3 Matrix** in `.cursor/skills/komorebi-bug-hunt-loop/references/runtime-and-ui-matrix.md`:
- Onboarding (`GET /api/setup/options`, `POST /api/setup/companion` in Thai `th`), `GET /api/chat/greeting`, WebSocket `/ws/chat` (`/status`, `/clear`, token auth `401` vs `200`).
- Simulated `POST /webhook/line` (invalid signature → `400/401/403`, valid HMAC verify ping → `200`, `follow` event, burst text debounce).
- CLI checks via `control_komorebi.py cli --run-id phase4 --`: `doctor`, `storage status`, `storage prune --dry-run`, `service status` (plus unit-test `windows_service.py` Task Scheduler XML schema 1.3 generation without touching the host's real Windows Task Scheduler!).
- Save proof outputs under `.verification-evidence/phase4/` and ALWAYS run `control_komorebi.py cleanup --run-id phase4`.

- [ ] **Step 4: Write regression tests in `tests/test_bug_hunt_channels_runtime.py` & fix all bugs**

Pin Review Focus #3 (LINE `replyToken` expiry fallback + monthly push cap) and Review Focus #4 (Web vs LINE cross-channel identity/state sync) plus every runtime/CLI bug discovered.

- [ ] **Step 5: Run full verification gate, ensure isolated cleanup, update `BUG_LEDGER.md` & commit**

Run:
```powershell
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cleanup --run-id phase4
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: 100% pass, 0 ruff errors, no orphan python processes. Update `SEAM-06` and Phase 4 row in `docs/bug-hunt/BUG_LEDGER.md`, then commit:
```powershell
git add -A
git commit -m "fix(channels): harden LINE webhook debounce/fallback, cross-channel sync, and runtime CLI"
```

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 4 (Phase 4)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md`, `.cursor/skills/verify-komorebi/SKILL.md` และ `.cursor/skills/komorebi-bug-hunt-loop/references/runtime-and-ui-matrix.md` ร่วมกับแผน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md` โดยรอบนี้ให้ทำเฉพาะ **Phase 4 (Round 4): Multi-Channel Runtime Wiring — LINE Bot, WebSocket /ws/chat, CLI & Windows Service**:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` และตรวจเจาะลึก `SEAM-06` (การซิงก์สถานะและ config ระหว่าง Web `app.py` กับ `SessionManager` ของ LINE/Telegram)
2. ไล่ตรวจ `line_bot.py`, `tts.py`, `app.py` (`/webhook/line`, `/media/line/{token}`, `/ws/chat`), `doctor.py`, และ `windows_service.py` ตาม Step 1–2 ของ Phase 4
3. ใช้ `control_komorebi.py` รันแอปแบบ isolated (`--run-id phase4` ห้ามแตะ `~/.herandhim/` จริงเด็ดขาด) เพื่อยิงทดสอบ API, WebSocket `/ws/chat`, LINE Webhook HMAC signature/events, และ CLI (`doctor`, `storage`, `service status`) ตาม Pass 3 Matrix แล้วสั่ง `cleanup` ทุกครั้ง
4. บันทึกบัคลง `BUG_LEDGER.md` เขียน failing regression tests ใน `tests/test_bug_hunt_channels_runtime.py` แก้ที่ต้นตอ รัน `compileall` + `ruff` + `pytest` ให้ผ่าน 100% แล้ว `git commit`
```

---

## Phase 5 (Round 5): Web Dashboard UI (`index.html`), Config Schema & Live Browser 7-Tab Smoke

**Files:**
- Inspect/Modify: `herandhim/web/static/index.html`, `herandhim/web/app.py` (`_validate_config_dict`, `_api_config_get`, `_api_config_save`, `/api/*`), `herandhim/web/sanctum_api.py`, `herandhim/config.py`
- Test: `tests/test_bug_hunt_web_dashboard.py` + `tests/test_web_settings.py` + Live Browser verification via Browser MCP / Chrome DevTools MCP / Playwright against isolated `control_komorebi.py` instance
- Update: `docs/bug-hunt/BUG_LEDGER.md` (`SEAM-07` + Phase 5 row)

**Interfaces:**
- Consumes: Phases 1–4 fixes + `.cursor/skills/komorebi-bug-hunt-loop/references/runtime-and-ui-matrix.md` (Pass 4)
- Produces: 100% aligned `index.html` ↔ `app.py` / `sanctum_api.py` contracts, complete Phase 3–8 Settings validation & persistence, accurate Dashboard status/bonding display, and zero-error live browser smoke across all 7 tabs

- [ ] **Step 1: Audit `app.py:_validate_config_dict`, `config.py` & `#tab-settings` (`SEAM-07` / Review Focus #5)**

Compare every config helper in `herandhim/config.py` (lines 220–360) against `app.py:_validate_config_dict` and `index.html` `#tab-settings` / `#tab-integrations`:
- Check `channels.line.textDebounceSec`, `channels.line.burstMode` (`quota_saver` | `realistic`), `channels.line.sendStickers`, `web.textDebounceSec`, `web.burstPacing`, `relationship.startMode`, `relationship.pacing`, `relationship.conflictSensitivity`, `life.busyMode`, `life.humanImperfection`, `proactive.dReflection`, `voiceSurprise.enabled`, `voiceSurprise.cooldownHours`, `voiceSurprise.maxChars`, and `agent.idleOnlyCompaction`.
- Fix any missing validation bounds, dropped keys during `_deep_merge_config`, secret-masking leaks, or broken form bindings in `index.html`.

- [ ] **Step 2: Audit `sanctum_api.py` & Dashboard endpoints against Phase 4–8 Core State (`SEAM-07`)**

Inspect `herandhim/web/sanctum_api.py` (`status`, `milestones`, `photos`):
- Check `compute_bonding_score` / `compute_bonding_level` vs Phase 4.3 `RelationshipStore` 4-stage model (`just_met`, `getting_close`, `dating`, `deeply_bonded`) so `#tab-dashboard` does not display a contradictory stage/score right after setup!
- Check `sanctum/status` companion activity display vs Phase 6.1 `LifeSim.get_current_activity()` so the dashboard reflects the companion's actual structured 24h schedule and Thai mood.
- Check `sanctum/photos` and `#tab-moments` rendering of `pinned: true` photos and Thai milestone timestamps.

- [ ] **Step 3: Audit every `fetch()` URL, WebSocket payload & DOM ID in `index.html` (4,257 lines)**

Cross-check all frontend API calls, response JSON property names, and element `getElementById` lookups across:
- Setup Wizard (`th` language, pronouns, relationship start & pacing) → Getting Started 3-button screen (`4.1`) → `#tab-chat` First Greeting & Starter Chips (`4.4`).
- All 7 tabs: `#tab-dashboard`, `#tab-chat`, `#tab-tools`, `#tab-memories`, `#tab-moments`, `#tab-settings`, `#tab-integrations`.

- [ ] **Step 4: Run Live Browser Smoke Test (Pass 4 Matrix) on isolated instance**

Launch isolated server via `control_komorebi.py launch --serve --run-id phase5`, open `base_url` in Browser MCP / Chrome DevTools MCP / Playwright, and execute every item in **Pass 4** of `references/runtime-and-ui-matrix.md`:
- Complete Thai Setup Wizard → verify Getting Started 3 buttons → click into `#tab-chat` and verify Starter Chips.
- Click through all 7 tabs, save Settings (`POST /api/config`), reload (`F5`), and confirm saved values persist.
- Capture Console messages and Network requests: require **0 uncaught JS errors** and **0 unexpected `4xx/5xx` responses**.
- Run `control_komorebi.py cleanup --run-id phase5`.

- [ ] **Step 5: Write regression tests in `tests/test_bug_hunt_web_dashboard.py`, run full gate, update ledger & commit**

Pin Review Focus #5 (full Phase 3–8 config save/load round-trip + `sanctum/status` alignment with `RelationshipStore` & `LifeSim`) plus all UI/API bugs fixed.
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
git add -A
git commit -m "fix(web): align dashboard UI, settings validation, and sanctum status with Phase 3-8 state"
```

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 5 (Phase 5)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md`, `.cursor/skills/verify-komorebi/SKILL.md` และ `.cursor/skills/komorebi-bug-hunt-loop/references/runtime-and-ui-matrix.md` (โดยเฉพาะ Pass 4) ร่วมกับแผน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md` โดยรอบนี้ให้ทำเฉพาะ **Phase 5 (Round 5): Web Dashboard UI (index.html), Config Schema & Live Browser 7-Tab Smoke**:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` และตรวจเจาะลึก `SEAM-07`
2. ไล่ตรวจ `herandhim/web/app.py` (`_validate_config_dict`, `/api/config`), `herandhim/web/sanctum_api.py` (ความตรงกันกับ `RelationshipStore` 4 ขั้นและ `LifeSim.get_current_activity()`), `herandhim/config.py`, และ `herandhim/web/static/index.html` ทั้งหมดตาม Step 1–3 ของ Phase 5
3. รันแอปแบบ isolated ด้วย `control_komorebi.py` (`--run-id phase5`) แล้วใช้เครื่องมือ Browser เปิดหน้าเว็บจริงทดสอบตั้งแต่ Thai Onboarding Wizard → หน้าเลือก 3 ปุ่ม → กดครบทั้ง 7 แท็บ (`#tab-dashboard` ถึง `#tab-integrations`) → ทดสอบแก้และบันทึก Settings → รีเฟรชหน้า เช็กจน Console Errors = 0 และ Failed Network (`4xx/5xx`) = 0 แล้วสั่ง `cleanup`
4. บันทึกบัคลง `BUG_LEDGER.md` เพิ่มเทสต์ใน `tests/test_bug_hunt_web_dashboard.py` รัน `compileall` + `ruff` + `pytest` ให้ผ่าน 100% แล้ว `git commit`
```

---

## Phase 6 (Round 6+): End-to-End 5-Pass Convergence Sweep (วนซ้ำจน 0 Critical/High)

**Files:**
- Audit: `git diff` across all Phase 1–5 stabilization commits, `docs/bug-hunt/BUG_LEDGER.md`, and full `herandhim/` + `tests/` tree
- Verify: All 5 Passes in `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md`

**Interfaces:**
- Consumes: Completed Phases 1–5 + `docs/bug-hunt/BUG_LEDGER.md` (with `SEAM-01`..`SEAM-07` all resolved)
- Produces: Ship-ready, verified `main` branch meeting the strict **Convergence Gate**

- [ ] **Step 1: Pass 1 — Full Static, Lint & Test Gate**

Run:
```powershell
.\.venv\Scripts\python.exe -m compileall -q herandhim tests
.\.venv\Scripts\python.exe -m ruff check herandhim/ tests/
.\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
Expected: 0 errors, 100% of test files collected and passing.

- [ ] **Step 2: Pass 2 — Cross-Commit Diff & 5-Rule Architecture Audit**

Review `git log` and diffs from Phases 1–5 against `.cursor/skills/komorebi-bug-hunt-loop/references/architecture-contracts.md`. Confirm no fix in Phase 3–5 broke an earlier contract in Phase 2 (e.g., sidecar schema, prompt cache static prefix purity, proactive hard gates, priority override, or `HERANDHIM_HOME` dynamic resolution) and confirm all `SEAM-01`..`SEAM-07` entries in `BUG_LEDGER.md` have concrete evidence/tests.

- [ ] **Step 3: Pass 3 — Isolated Runtime Harness End-to-End Smoke**

Launch a fresh isolated instance (`--run-id conv`), run `doctor`, test Thai companion setup, config save round-trip, `/api/sanctum/*`, `/ws/chat`, `/webhook/line` signature + burst message, and CLI `doctor` + `storage prune --dry-run`. Tear down with `cleanup --run-id conv`.

- [ ] **Step 4: Pass 4 — Live Browser 7-Tab Zero-Error Verification**

Open the isolated instance in a real browser, click through all 7 tabs (`#tab-dashboard`, `#tab-chat`, `#tab-tools`, `#tab-memories`, `#tab-moments`, `#tab-settings`, `#tab-integrations`), verify 0 JS console errors and 0 `4xx/5xx` network errors, then run `cleanup`.

- [ ] **Step 5: Pass 5 — Convergence Evaluation & Loop Decision**

Check `docs/bug-hunt/BUG_LEDGER.md`:
- **If ANY new `Critical` or `High` bug was discovered in Steps 1–4:** Fix it via `systematic-debugging` + regression test, commit, mark Phase 6 as `NEEDS_RE-RUN` in `BUG_LEDGER.md`, and instruct the operator to run **one more fresh Phase 6 round**.
- **If `0` new `Critical` or `High` bugs were found across all 4 passes (and 0 code edits were required for `Critical`/`High` defects):** Mark Phase 6 as `CONVERGED ✅` in `docs/bug-hunt/BUG_LEDGER.md`, commit the final ledger update, and report final metrics (total tests passed, total bugs fixed across rounds, any deferred `Low` items, and any `UNVERIFIED` external-credential paths).

### 📋 Prompt สั่งงาน AI สำหรับรอบที่ 6+ (Phase 6 — สั่งซ้ำจนกว่าจะขึ้น `CONVERGED ✅`)
```text
ให้อ่านและทำตาม skill `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md` ร่วมกับ **Phase 6 (Round 6+): End-to-End 5-Pass Convergence Sweep** ใน `docs/plans/2026-12-16-komorebi-bug-hunt-plan.md`:
1. อ่าน `docs/bug-hunt/BUG_LEDGER.md` ตรวจว่า `SEAM-01` ถึง `SEAM-07` และบัคจากรอบ 1–5 ถูกปิดพร้อม Regression Test ครบหรือยัง
2. รันตรวจแบบ End-to-End ครบทั้ง 5 ด่าน (Pass 1: `compileall` + `ruff` + `pytest` เต็มชุด -> Pass 2: ตรวจ diff ย้อนหลังเทียบกฎสถาปัตยกรรม 5 ข้อ -> Pass 3: รัน isolated runtime ผ่าน `control_komorebi.py` -> Pass 4: เปิด Browser จริงเช็กครบ 7 แท็บ Console/Network Error = 0 -> Pass 5: ประเมิน Convergence Gate)
3. กติกาเหล็ก: ถ้ารอบนี้ยังเจอบัค `Critical` หรือ `High` เพิ่มแม้แต่ 1 ตัว ให้แก้ตาม `systematic-debugging` + เพิ่ม regression test + commit แล้วตั้งสถานะใน `BUG_LEDGER.md` เป็น `NEEDS_RE-RUN` พร้อมแจ้งให้ฉันเปิดรอบ Convergence ซ้ำอีกรอบ ห้ามประกาศ `CONVERGED ✅` จนกว่าจะผ่านครบทั้ง Pass 1–4 ในรอบเดียวโดยไม่เจอบัค `Critical`/`High` ใหม่เลย
```
