---
name: komorebi-bug-hunt-loop
description: Use when hunting, auditing, or fixing cross-phase regressions, runtime wiring gaps, async race conditions, or UI/API mismatches in Komorebi AI (herandhim), especially after roadmap implementation or during multi-round stabilization.
---

# Komorebi Bug-Hunt Loop

## Overview

Multi-pass bug-hunting and stabilization discipline for **Komorebi AI** (`herandhim`). Replaces open-ended "find bugs" sweeps with deterministic gates, real cross-phase contract checks, isolated runtime driving, regression tests, and a persistent cross-round ledger (`docs/bug-hunt/BUG_LEDGER.md`).

**REQUIRED SUB-SKILLS:**
- Use `systematic-debugging` before proposing or writing ANY fix.
- Use `verify-komorebi` (`.cursor/skills/verify-komorebi/SKILL.md`) for all runtime/API/CLI/UI checks so `~/.herandhim/` is never touched.
- Use `verification-before-completion` before claiming any round or pass is green.

## Iron Laws

1. **Zero Blind Tests:** Never use `unittest discover` as a substitute for `pytest`. Every round MUST run `.venv\Scripts\python.exe -m compileall -q herandhim tests`, `.venv\Scripts\python.exe -m ruff check herandhim/ tests/`, and `.venv\Scripts\python.exe -m pytest tests/ -v --tb=short` with **0 skipped due to missing dependencies**.
2. **Root Cause + Failing Test First:** No `try/except Exception: pass` symptom masking. For every `Critical`, `High`, or `Medium` bug: record in `docs/bug-hunt/BUG_LEDGER.md` → write a failing test reproducing the exact contract/wiring breach → apply minimal root-cause fix → verify full suite passes.
3. **Trace Real Call Sites, Not Just Mocks:** Unit tests that `MagicMock` `Agent`, `SessionManager`, or `ProactiveMessenger` hide monolith wiring bugs. Verify real runtime paths across `server.py`, `web/app.py`, `core/agent.py`, `scheduler/proactive.py`, and `channels/line_bot.py`.
4. **Isolated Runtime Cleanup:** Every `control_komorebi.py launch` MUST end with `control_komorebi.py cleanup --run-id <run_id>` (even on failure).

## The 5-Pass Loop

Execute the passes scoped by the active campaign phase (or all 5 passes in a full convergence sweep):

- **Pass 1 — Static & Full Test Gate:** Run `compileall`, `ruff check`, and full `pytest tests/`. Compare `web/app.py` + `web/sanctum_api.py` routes and `_validate_config_dict` against `config.py` helpers and `web/static/index.html` fetches/DOM IDs.
- **Pass 2 — Cross-Phase Architecture Audit:** Audit against the 5 Core Architectural Rules in `ROADMAP.md` using [references/architecture-contracts.md](references/architecture-contracts.md).
- **Pass 3 — Isolated Runtime Harness:** Drive HTTP endpoints, `/ws/chat`, `/webhook/line` (HMAC signature + burst debounce), and CLI (`doctor`, `storage`, `service`) via `control_komorebi.py` using [references/runtime-and-ui-matrix.md](references/runtime-and-ui-matrix.md).
- **Pass 4 — Live Browser Smoke:** Open isolated `base_url` in Browser MCP / Playwright, exercise Onboarding + all 7 dashboard tabs (`#tab-dashboard` through `#tab-integrations`), verify 0 console errors and 0 `4xx/5xx` network failures.
- **Pass 5 — Fix, Regression Test & Ledger Update:** Fix findings via TDD, update `docs/bug-hunt/BUG_LEDGER.md`, re-run Pass 1, and commit atomically per logical fix batch.

## Convergence Gate (When to Stop)

A full sweep is **CONVERGED** only when ALL hold in the same pass **without new code edits afterward**:
- `compileall`, `ruff check herandhim/`, and `pytest tests/` pass 100% (all test files collected).
- **0 open `Critical` or `High` bugs** remain in `docs/bug-hunt/BUG_LEDGER.md`, and every fixed `Critical`/`High` entry names its regression test (`tests/test_...::test_...`).
- If any `Critical` or `High` bug was fixed during a Convergence Sweep round, **at least one more full verification pass is mandatory** after the fix.
- Any pass blocked by missing external credentials/tools is marked `UNVERIFIED (reason)` in the ledger—never `CLEAN`.

## Red Flags — Stop Rationalizing

| Thought | Reality |
|---------|---------|
| "`unittest` passed 135 tests, good enough" | 13 legacy `pytest` files failed to import. Run `pytest tests/`. |
| "Phase unit tests pass with `MagicMock`" | Mocks skip real wiring in `agent.py`, `proactive.py`, `server.py`, and `app.py`. Trace real callers. |
| "I'll wrap it in `try/except: pass` so it doesn't crash" | Silent swallowing hides broken schemas and lost user memories. Fix the contract mismatch and log warnings. |
| "I fixed 4 High bugs and `pytest` passed—converged!" | Fixes in 3,000-line monoliths introduce neighbor regressions. Run a fresh post-fix sweep to confirm 0 new `Critical`/`High`. |
