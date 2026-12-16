# Komorebi AI — Cross-Round Bug-Hunt Ledger

> **Single Source of Truth Across Rounds:** Every AI session running `.cursor/skills/komorebi-bug-hunt-loop/SKILL.md` MUST read this file first and update both tables before finishing its round.

## 1. Phase / Round Execution Status

| Phase (Round) | Focus Area | Status | Pytest Collected / Passed | Ruff Errors | Open Crit/High | Commit SHA | Notes |
|---------------|------------|--------|---------------------------|-------------|----------------|------------|-------|
| **Phase 1 (Round 1)** | Toolchain (`pytest` + `ruff`), 29-File Baseline & Legacy Regressions | `DONE` | 612 collected / 612 passed (30 files: 29 baseline + `test_bug_hunt_baseline.py`) | 0 (`herandhim/` & `tests/`) | 0 | *(Phase 1 commit)* | Installed `pytest 9.2.0` + `ruff 0.17.7` in `.venv`; fixed `BUG-001`..`BUG-005` |
| **Phase 2 (Round 2)** | Core Agent Loop, Unified Sidecar, Prompt Cache/`[[VOLATILE]]` & Memory (Phases 1, 3, 4, 5, 7) | `PENDING` | — | — | — | — | Audit `agent.py`, `turn_sidecar.py`, `routing.py` |
| **Phase 3 (Round 3)** | Life Sim, Smart Proactive Pipeline, Schedulers & Concurrency (Phases 6, 8) | `PENDING` | — | — | — | — | Audit `proactive.py`, `cron.py`, `server.py`, JSONL locks |
| **Phase 4 (Round 4)** | Multi-Channel Wiring: LINE Webhook, `/ws/chat`, CLI & Windows Service (Phases 2, 3.5, 3.8, 4.4, 8.4) | `PENDING` | — | — | — | — | Drive isolated runtime via `control_komorebi.py` |
| **Phase 5 (Round 5)** | Web Dashboard UI (`index.html`), Config Schema & Live Browser 7-Tab Smoke | `PENDING` | — | — | — | — | Drive isolated UI via Browser MCP / Playwright |
| **Phase 6 (Round 6+)** | Full 5-Pass Convergence Sweep (Repeat until 0 new Critical/High) | `PENDING` | — | — | — | — | Mandatory clean pass after last Crit/High fix |

---

## 2. Pre-Seeded High-Risk Seams (`[TO-AUDIT]`)

These structural seams were identified during post-Phase-8 static recon. The owning Phase MUST inspect each item and update its status to either `CONFIRMED -> BUG-XXX` (and log in Section 3) or `VERIFIED_SAFE (with file:line proof)`.

| Seam ID | Owning Phase | Target Files | Risk / Hypothesis to Verify | Status |
|---------|--------------|--------------|-----------------------------|--------|
| `SEAM-01` | Phase 1 | `tests/test_*.py` (13 `pytest` files) vs Phases 3–8 | 13 legacy `pytest` test files (`test_companion.py`, `test_companion_behavior.py`, `test_web_access.py`, `test_memory_consolidation.py`, `test_skills.py`, `test_soul.py`, `test_single_machine.py`, `test_stt_provider.py`, `test_tts_provider.py`, `test_vision_provider.py`, `test_voice_reply.py`, `test_comfy_identity.py`, `test_docker_entrypoint.py`) have never been executed against Phases 3–8 (~16k new lines). | `VERIFIED_FIXED` (`BUG-001`, `BUG-003` fixed; all 30 test files / 612 tests pass) |
| `SEAM-02` | Phase 2 | `herandhim/core/agent.py`, `herandhim/core/turn_sidecar.py` | `_update_affect` runs `_do_affect_analysis` inside `ThreadPoolExecutor(max_workers=2)`. Concurrent rapid turns may race on JSON/JSONL writes (`RelationshipStore`, `EmotionalState`, `ConflictStore`, `AttunementStore`, `CoupleCulture`) or lose `contextvars` (tenant/timezone) inside worker threads. Also verify `_pending_*` volatile ack flags across multi-round tool calls / exceptions. | `TO-AUDIT` |
| `SEAM-03` | Phase 2 | `herandhim/core/agent.py` (`chat` vs `chat_stream`), `herandhim/web/app.py` (`/ws/chat`) | When `web_burst_pacing()` is `False`, `chat_stream` streams raw `on_token` chunks BEFORE `_finalize_reply` applies `clean_thai_ai_slop()`. Also verify `agent.language == "th"` is actually persisted to `herandhim.json` during `POST /api/setup/companion` and CLI `onboard` (not just `SOUL.md` template language). | `TO-AUDIT` |
| `SEAM-04` | Phase 3 | `herandhim/scheduler/proactive.py`, `herandhim/scheduler/selfie_task.py`, `herandhim/scheduler/cron.py` | Legacy paths (`_maybe_send_wish`, `_maybe_send_selfie`, `SelfieScheduler`, `CronScheduler._run_job`) may bypass Phase 6.3 `evaluate_hard_gates`, `ProactiveCandidate` queue, companion `sleeping`/`busy` checks, or LINE monthly push quota tracking. | `TO-AUDIT` |
| `SEAM-05` | Phase 3 & 4 | `herandhim/core/image_gen/photo_album.py`, `herandhim/core/storage.py` | Phase 8.3 added `pinned: true` to protect throwback photos from 30-day pruning (`retention_days`), but verify BOTH `photo_album` cleanup AND CLI `storage prune` honor `pinned: true`. | `TO-AUDIT` |
| `SEAM-06` | Phase 4 | `herandhim/web/app.py` (`_get_agent`) vs `herandhim/server.py` (`SessionManager`) | Web Chat creates/caches its own `Agent` instance while LINE (`line:{user_id}`) and Telegram (`tg:{chat_id}`) use `SessionManager`. Check whether memory/relationship/emotion/culture stores split or clobber each other across Web vs LINE and whether LINE `replyToken` expiry falls back safely to quota-checked Push. | `TO-AUDIT` |
| `SEAM-07` | Phase 5 | `herandhim/web/app.py` (`_validate_config_dict`), `herandhim/web/sanctum_api.py`, `herandhim/web/static/index.html` | Phases 7–8 made 0 edits to `app.py`, `sanctum_api.py`, and `index.html`. Check `_validate_config_dict` and `#tab-settings` for missing Phase 3–8 config keys (`channels.line.textDebounceSec`, `channels.line.burstMode`, `web.textDebounceSec`, `web.burstPacing`, `voiceSurprise.*`, `agent.idleOnlyCompaction`), and check `sanctum_api.py` (`compute_bonding_score` vs `RelationshipStore` 4-stage model + `LifeSim` live status). | `TO-AUDIT` |

---

## 3. Confirmed Findings & Fix Ledger

**Severity Levels:**
- `Critical`: Crash, data loss/corruption, security/auth bypass, crisis safety failure, infinite loop, or broken startup.
- `High`: Roadmap feature broken at runtime/wiring level, architectural rule (1–5) violated, quota leak, or cross-channel state corruption.
- `Medium`: Edge-case misbehavior, UI/API validation mismatch, degraded UX with workaround, or flaky async timing.
- `Low`: Cosmetic UI polish, minor log noise, or non-breaking lint/dead code.

**Statuses:** `OPEN` → `IN_PROGRESS` → `VERIFIED_FIXED` (or `DEFERRED_LOW` with justification).

| Bug ID | Severity | Phase Found | File & Line | Symptom & Root Cause | Status | Regression Test (`file::test`) | Fix Commit |
|--------|----------|-------------|-------------|----------------------|--------|--------------------------------|------------|
| `BUG-001` | `High` | Phase 1 | `herandhim/core/agent.py:2466-2468` | `Agent.clear_history()` called `.clear()` unconditionally on `_pending_attunement_ids`, `_pending_celebrated_arc_ids`, and `_pending_joke_ids`, raising `AttributeError` when those Phase 7/8 attributes were not pre-set (e.g. `Agent.__new__(Agent)` in `test_clear_chat_tool.py::test_maybe_clear_after_turn_runs_clear`). Fixed by resetting them with `= []`. | `VERIFIED_FIXED` | `tests/test_clear_chat_tool.py::test_maybe_clear_after_turn_runs_clear` | *(Phase 1 commit)* |
| `BUG-002` | `Medium` | Phase 1 | `herandhim/core/agent.py:1881,2618` | Ruff `F821` undefined names: line 1881 referenced nonexistent `_stage_now` (`_stage_now if "_stage_now" in locals() else ...`); line 2618 annotated `message_obj: Any` without `from typing import Any` (`get_type_hints(Agent._finalize_reply)` raised `NameError`). Fixed by simplifying stage call and importing `Any`. | `VERIFIED_FIXED` | `tests/test_bug_hunt_baseline.py::test_agent_finalize_reply_type_hints_resolve` | *(Phase 1 commit)* |
| `BUG-003` | `Medium` | Phase 1 | `tests/test_docker_entrypoint.py:221` | `test_main_prints_the_token_and_locks_the_file_down` asserted `(path.stat().st_mode & 0o777) == 0o600` unconditionally, failing on Windows (`0o666`) where MSVC `_chmod` ignores group/other bits. Fixed by spying on `Path.chmod` to assert `0o600` is applied on all OSes while retaining the `st_mode` bit check on POSIX (`os.name != "nt"`). | `VERIFIED_FIXED` | `tests/test_docker_entrypoint.py::test_main_prints_the_token_and_locks_the_file_down` | *(Phase 1 commit)* |
| `BUG-004` | `High` | Phase 1 | `herandhim/config.py:26,37-46`, `herandhim/daemon.py:22-25`, `herandhim/scheduler/heartbeat.py:67` | Import-time `HERANDHIM_HOME` / `Path.home()` caching & stale cache key: `config._HERANDHIM_BASE` cached `HERANDHIM_HOME` at import and `config._tenant_key()` returned `""`; `daemon.py` froze `HERANDHIM_DIR`/`PID_FILE`/`LOG_FILE`/`META_FILE` to `~/.herandhim` at import time. Fixed with dynamic `config.home()` / `_tenant_key()` and call-time helpers in `daemon.py` (+ PEP 562 `__getattr__`). | `VERIFIED_FIXED` | `tests/test_bug_hunt_baseline.py::test_switching_herandhim_home_env_mid_process_isolates_config_and_daemon` | *(Phase 1 commit)* |
| `BUG-005` | `Low` | Phase 1 | `herandhim/` (28 ruff errors) & `tests/` (47 ruff errors) | Baseline lint issues: unused imports (`F401`: `agent.py:42`, `temporal_index.py:17`, 4 in `tests/`), unused local (`F841`: `co_experience.py:285`, 1 in `tests/`), ambiguous var (`E741`: `conflict.py:102`), multi-statement lines (`E702`: 7 in `tests/`), unsorted imports (`I001`: 22 in `herandhim/`, 35 in `tests/`). All resolved cleanly. | `VERIFIED_FIXED` | `ruff check herandhim/ tests/` (0 errors) | *(Phase 1 commit)* |
