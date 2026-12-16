# Runtime Harness & Live Browser Verification Matrix (Passes 3 & 4)

Always run runtime and browser checks against an **isolated instance** managed by `.cursor/skills/verify-komorebi/scripts/control_komorebi.py`. Never run against `~/.herandhim/`.

---

## Pass 3: Isolated Runtime API, Webhook, WebSocket & CLI Matrix

### 1. Boot & Health Baseline
```powershell
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py launch --serve --run-id bughunt
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py doctor --run-id bughunt
```
*(Run `launch --serve` as a background daemon on Windows Job-Object runners; ALWAYS run `cleanup --run-id bughunt` in teardown.)*

### 2. Onboarding, Thai Identity & Config Round-Trip
- [ ] `GET /api/setup/options` → includes `"th"` language, pronouns, relationship `startMode` (`just_met` / `dating`), and `pacing` (`fast` / `balanced` / `slow_burn`).
- [ ] `POST /api/setup/companion` with Thai Girlfriend/Boyfriend payload → generates localized Thai `SOUL.md` and `persona.md`; confirm via `GET /api/identity` and `GET /api/setup/companion`.
- [ ] `GET /api/config` → verify secret masking (`_mask_secrets`) does not corrupt non-secret fields.
- [ ] `POST /api/config` → test round-trip saving of **all Phase 2–8 settings**:
  - `channels.line` (`channelSecret`, `channelAccessToken`, `allowedUsers`, `monthlyPushCap`, `imageDebounceSec`, `textDebounceSec`, `burstMode`, `sendStickers`)
  - `relationship` (`startMode`, `pacing`, `conflictSensitivity`)
  - `life` (`busyMode`, `humanImperfection`)
  - `proactive` (`enabled`, `quietStart`, `quietEnd`, `maxDaily`, `dReflection`)
  - `voiceSurprise` / `tts` / `web` (`burstPacing`, `textDebounceSec`)
  - Verify `GET /api/config` reflects every saved key without dropping fields or returning `400`/`500`.

### 3. Sanctum & Dashboard Data Endpoints
- [ ] `GET /api/status` → returns `200` valid JSON including runtime scheduler/channel fields.
- [ ] `GET /api/sanctum/status` → verify companion status/activity and bonding stage/score match `LifeSim.get_current_activity()` and `RelationshipStore` (no stale hardcoded `50.0` vs `just_met` mismatch).
- [ ] `GET /api/sanctum/milestones` & `GET /api/sanctum/photos` → return `200` valid JSON cleanly on both empty state and seeded state (including `pinned: true` photos).
- [ ] `GET /api/memories`, `GET /api/memory/index`, `GET /api/skills`, `GET /api/tools`, `GET /api/chat/history`, `GET /api/chat/greeting` → all return `200` without unhandled tracebacks when no LLM key is set or when mocked/configured.

### 4. WebSocket `/ws/chat` & LINE Webhook `/webhook/line`
- [ ] **WebSocket `/ws/chat`:**
  - Connect to `ws://127.0.0.1:<port>/ws/chat` (verify `401`/close when `--token` is enabled without auth, and success with token).
  - Test `/status` and `/clear` slash commands over WebSocket.
  - Test First Greeting (`GET /api/chat/greeting`) + Starter Chips structure (`first_meet`).
- [ ] **LINE Webhook (`POST /webhook/line`):**
  - Missing or invalid `X-Line-Signature` → rejected (`400`/`401`/`403`), never `500`.
  - Valid HMAC-SHA256 signature with `events: []` (LINE Verify webhook ping) → returns `200 OK` immediately.
  - Simulated `follow` event & burst `message` events (text, sticker, image, audio) → verify inbound debounce coalesces rapid text bubbles and handles expired/missing credentials gracefully without crashing the FastAPI event loop.
  - `GET /media/line/<invalid_token>` → returns `404` cleanly (no path traversal!).

### 5. CLI Subcommands (against isolated `HERANDHIM_HOME`)
```powershell
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cli --run-id bughunt -- doctor
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cli --run-id bughunt -- storage status
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cli --run-id bughunt -- storage prune --dry-run
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cli --run-id bughunt -- service status
```
- [ ] Confirm exit codes, valid UTF-8 Thai output on Windows `cp874`/`cp1252` consoles (no `UnicodeEncodeError`!), and zero writes to real `~/.herandhim/` or real Windows Task Scheduler during `status`/dry-run.

### 6. Teardown
```powershell
.\.venv\Scripts\python.exe .cursor\skills\verify-komorebi\scripts\control_komorebi.py cleanup --run-id bughunt
```

---

## Pass 4: Live Browser Dashboard Smoke Checklist

Drive the running isolated `base_url` with a real browser tool (Browser MCP / Chrome DevTools MCP / Playwright):

1. **Initial Boot & LLM Key / Setup Wizard Modal:**
   - [ ] Page loads with `0` uncaught JS exceptions in Console and `0` failed static asset requests (`tailwind`, `logo.png`, `favicon.png`, `default-hero.jpg`).
   - [ ] Completing the Setup Wizard in Thai (`th`) transitions cleanly to the **Phase 4.1 Getting Started screen** with all 3 action buttons (`เริ่มคุยบนเว็บเลย`, `เชื่อมต่อ LINE`, `เชื่อมต่อ Telegram`).
2. **7-Tab Navigation Sweep:**
   Click each tab handle and inspect DOM rendering + Network responses + Console errors:
   - [ ] `#tab-dashboard` — Companion live status, bonding progress, hero card/caption render without `undefined`/`NaN`.
   - [ ] `#tab-chat` — First greeting / Starter Chips render; sending message or `/status` updates UI cleanly without duplicate bubble glitches.
   - [ ] `#tab-tools` — Skills & tools list renders; toggle/connect modals open without JS errors.
   - [ ] `#tab-memories` — Memory entries, `MEMORY.md` / index editor load and save cleanly.
   - [ ] `#tab-moments` — Milestones & photo album (including pin state if applicable) render cleanly.
   - [ ] `#tab-settings` — All config inputs populate accurately from `/api/config`, save via `POST /api/config` with toast confirmation, and persist across page reload (`F5`).
   - [ ] `#tab-integrations` — LINE & Telegram setup forms load, mask secrets properly, and save without breaking existing fields.
