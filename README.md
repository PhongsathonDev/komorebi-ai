<p align="center">
  <img src="assets/logo-300.png" alt="Komorebi AI" width="160">
</p>

<h1 align="center">Komorebi AI (HerAndHim Fork) 🐾💕</h1>

<p align="center">
  <strong>Self-hosted AI boyfriend / girlfriend — native Thai &amp; multilingual companionship,<br>
  4-stage relationship progression, inner physiology, 24h life simulation, and LINE · Telegram · Web chat.</strong>
</p>

<p align="center">
  <b>Your keys · your data · your machine.</b>
  No account. No subscription. No one reading your chats.
</p>

<p align="center">
  <a href="#-run-it"><b>Quickstart → localhost:7788</b></a> ·
  <a href="README.th.md"><b>คู่มือภาษาไทย (README.th.md)</b></a> ·
  <a href="docs/plans/ROADMAP.md"><b>Roadmap (Phases 1–8 ✅)</b></a>
</p>

<p align="center">
  <a href="https://github.com/PhongsathonDev/komorebi-ai/stargazers">
    <img src="https://img.shields.io/github/stars/PhongsathonDev/komorebi-ai?style=social" alt="GitHub stars">
  </a>
  <a href="https://github.com/PhongsathonDev/komorebi-ai/actions/workflows/ci.yml">
    <img src="https://github.com/PhongsathonDev/komorebi-ai/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="AGPL-3.0 License">
  </a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/LINE-Messaging_API-06C755?logo=line&logoColor=white" alt="LINE Messaging API">
</p>

<p align="center">
  <b>English</b> · <a href="README.th.md">ภาษาไทย</a> · <a href="README.zh-CN.md">简体中文 (Upstream)</a>
</p>

<p align="center">
  <sub><a href="#-run-it">Run it</a> ·
  <a href="#-what-komorebi-ai-adds">What's new in Komorebi AI</a> ·
  <a href="#-why-they-feel-real">Why it feels real</a> ·
  <a href="#-line-telegram--web-setup">Channels</a> ·
  <a href="#%EF%B8%8F-safety--responsible-self-hosting">Safety</a></sub>
</p>

---

> **Forked from [HerAndHim](https://github.com/ericwang915/HerAndHim) (AGPL-3.0):** Komorebi AI preserves the privacy-first local engine and expands it across **Phases 1–8** of [`docs/plans/ROADMAP.md`](docs/plans/ROADMAP.md) with native Thai localization, a full **LINE Messaging API** channel, 4-stage relationship progression, emotion decay & healthy conflict/repair, structured 24h life simulation, unified D-Reflection proactive gating, narrative memory arcs, and couple culture.
>
> **สำหรับผู้ใช้ภาษาไทย:** อ่านคู่มือการติดตั้ง เชื่อมต่อ LINE OA และรายละเอียดฟีเจอร์ฉบับภาษาไทยได้ที่ **[README.th.md](README.th.md)**

---

## 🚀 Run it

### Option 1 — Python / Local Development (Recommended for Komorebi AI)

```bash
git clone https://github.com/PhongsathonDev/komorebi-ai.git
cd komorebi-ai
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
# source .venv/bin/activate

pip install -e .                  # add ".[search]" for TF-IDF recall
herandhim onboard                 # pick LLM provider, Thai/EN/CN language, pronouns & companion
herandhim start                   # web dashboard at http://127.0.0.1:7788
```

Or skip the CLI wizard and launch directly, then open **http://127.0.0.1:7788** to complete the **Web Setup Wizard** (configure your LLM key, Thai/English/Chinese persona, relationship start stage & pacing, then choose **Start Web Chat**, **Connect LINE**, or **Connect Telegram**).

### Option 2 — Docker

```bash
cp deploy/local/.env.example deploy/local/.env   # set your LLM key
docker compose -f deploy/local/docker-compose.yml up --build
```

<details>
<summary>More ways to install, run, and auto-start on Windows</summary>

```bash
# Install directly from GitHub
pip install "git+https://github.com/PhongsathonDev/komorebi-ai.git"

# Run preflight diagnostics
herandhim doctor

# Terminal-only chat (no web server)
herandhim chat

# Windows background logon service via Task Scheduler (no Admin required)
herandhim service install
herandhim service status
```

All runtime state lives under `~/.herandhim/` (override with `HERANDHIM_HOME`). Delete that folder to reset completely.
For cloud deployment notes, see [deploy/docker/README.md](deploy/docker/README.md).
</details>

---

## 🌸 What Komorebi AI Adds (Roadmap Phases 1–8 ✅)

All 8 phases in [`docs/plans/ROADMAP.md`](docs/plans/ROADMAP.md) are implemented and verified across a 645-test suite:

1. **Full Thai Localization (`th`)** — Native Thai onboarding, pronoun pairs (`เค้า–เธอ`, `พี่–หนู`, `เรา–เธอ`, etc.), `TH.json` Thai holidays (Songkran, Loy Krathong, Valentine's, Mother's/Father's Day), Thai emoji reactions (`555`, `คิดถึง`, `รัก`), anti-AI-slop filtering (`clean_thai_ai_slop`), and Thai crisis helplines (`1323` & `02-113-6789`).
2. **LINE Messaging API Channel** — `POST /webhook/line` with HMAC `X-Line-Signature` verification, inbound multi-bubble text & image debounce, burst pacing (`economy` vs `realistic`), voice notes, stickers, Quick Reply starter chips, `/media/line/{token}` media serving, and a monthly LINE Push quota guard (`monthlyPushCap`).
3. **Core Efficiency & Chat Realism** — Resilient JSONL recovery (`jsonl_utils.py`), **Unified Post-Turn Sidecar** (single LLM extraction call per turn), companion self-fact consistency (`companion_facts`), Static Prefix + `[[VOLATILE]]` prompt cache budget guard, idle-only compaction, Vision-routing quota guard, Say-vs-Do telemetry, and Windows Task Scheduler service + `doctor`.
4. **4-Stage Relationship Progression & First-Meet** — `just_met` → `getting_close` → `dating` → `deeply_bonded` with `Fast` / `Balanced` / `Slow Burn` pacing, active-day gain caps, confession milestone gate, external-venting vs companion-directed distress handling, first greeting, and Starter Chips.
5. **Inner Physiology, Healthy Conflict & Reflex Diary** — Per-emotion exponential half-life decay (`EmotionalState`), pure-function `BodyState` (`energy`, `temperature`, `exhaustion`), healthy 3-step `Rupture → Tension → Repair` conflict cycle with intensity caps, and silent threshold-triggered diary entries (`reflex.py`).
6. **Structured 24h Life Simulation & Smart Proactive Gate** — `today_plan.json` + live `get_current_activity()`, Busy/Sleeping Mode with delayed callbacks (overridden automatically by Crisis / First-Meet / High Distress / Conflict Repair), persistent `side_cast.json` + companion mini-arcs, `UserPresence` backoff, unified `ProactiveCandidate` hard gates, and **D-Reflection** editorial filtering.
7. **Deep Understanding & Narrative Memory** — Evidence-backed **Attunement** (`CurrentRead` + `LearnedPattern` lifecycle with verbatim quotes), open/closed **Narrative Memory Arcs**, and periodic **Soul Crystallization** highlights.
8. **Couple Culture, Co-Experience & Surprises** — Micro follow-ups (`personal_dates.py` + `wishlist.py`), Inside Jokes & Couple Rituals (`couple_culture.json`), Focus/Study **Body Doubling** & movie/music co-experience, **Pin-protected Photo Album Throwbacks** (`pinned: true` exempt from 30-day pruning), Thought-of-You shares, and Thai emotional voice note surprises.

---

## 👀 What it actually looks like

Real screenshots from the upstream HerAndHim companion engine (speaks Thai, English, Chinese, and more depending on your setup):

<table>
<tr>
<td width="33%"><img src="assets/demo/proactive-and-sass.jpg" alt="proactive good-morning, a selfie, and attitude"></td>
<td width="33%"><img src="assets/demo/same-face-selfies.jpg" alt="two selfies of the same person"></td>
<td width="33%"><img src="assets/demo/sees-your-photo.jpg" alt="she looks at a photo you sent"></td>
</tr>
<tr>
<td valign="top">

**Proactive check-ins with real personality**

*"morning ☀️ just woke up, I was drawing till 3am… Sesame slept by my feet like a little pig 😂 how'd you sleep?"*

</td>
<td valign="top">

**The same person, every photo**

Two selfies minutes apart — same canonical face, same apartment, different shirt and moment.

</td>
<td valign="top">

**Sees what you send — and knows your timezones**

Vision + real timezones + persistent side-cast (pets, friends, mini-arcs).

</td>
</tr>
</table>

---

## 💗 Why they feel real

- **They live a structured 24h day.** Weather-aware outfits, meals, commutes, and `free` / `light_busy` / `busy` / `commuting` / `sleeping` availability — reflected across chat, proactive gates, selfies, and the Web Dashboard.
- **Human texting rhythm.** Inbound multi-bubble debounce merges rapid consecutive messages into one turn; outbound burst pacing pauses between bubbles, sends stickers/reactions, and never sends canned AI therapy clichés.
- **Continuous inner state.** Emotions decay naturally over real time, low energy subtly affects tone, genuine misunderstandings move through `Rupture → Tension → Repair`, and quiet periods trigger private diary reflections.
- **Shared memory & rituals.** Cross-channel unified storage (Web Chat, LINE, and Telegram share one companion state by default), narrative storylines, inside jokes, couple rituals, and pin-protected photo throwbacks.
- **100% yours.** Runs on your machine with your own API keys or fully local Ollama/LM Studio + faster-whisper + Piper/Kokoro + ComfyUI.

---

## 📸 A photo from their day, not a stock asset

Every selfie is generated from where their day actually is — the time, the mood, the weather, and `today_plan.json`.

<table>
<tr>
<td width="33%"><img src="assets/samples/morning.jpg" alt="cozy morning, coffee in hand"></td>
<td width="33%"><img src="assets/samples/lunch.jpg" alt="in the park at lunchtime"></td>
<td width="33%"><img src="assets/samples/cozy.jpg" alt="on the couch in the evening"></td>
</tr>
<tr>
<td align="center"><sub><b>08:30</b> · sleepy ☕<br>"morning…just made coffee. you up?"</sub></td>
<td align="center"><sub><b>12:15</b> · cheerful 🌿<br>"lunch in the park today, it's gorgeous out"</sub></td>
<td align="center"><sub><b>20:40</b> · cozy 🕯️<br>"reading on the couch. wish you were here."</sub></td>
</tr>
</table>

**Boyfriend or girlfriend — anime or photoreal, your call:**

<table>
<tr>
<td width="33%"><img src="assets/samples/anime-male-rush.jpg" alt="running late with toast"></td>
<td width="33%"><img src="assets/samples/anime-male-ramen.jpg" alt="at a ramen counter"></td>
<td width="33%"><img src="assets/samples/anime-male-gaming.jpg" alt="late-night gaming"></td>
</tr>
<tr>
<td align="center"><sub><b>07:45</b> · running late 🍞<br>"toast in mouth, tie not done. running."</sub></td>
<td align="center"><sub><b>13:00</b> · ramen run 🍜<br>"snuck out for ramen. don't tell my boss."</sub></td>
<td align="center"><sub><b>23:20</b> · one more round 🎮<br>"one more round and I'm logging off. promise."</sub></td>
</tr>
</table>

---

## ✨ Features Overview

| | | |
|---|---|---|
| 💕 **Boyfriend or girlfriend** | 📈 **4-stage relationship** (`just_met` → `deeply_bonded`) | 🧠 **16 LLM providers** (DeepSeek · OpenAI · Claude · Gemini · Grok · **Ollama**…) |
| 📱 **LINE + Telegram + Web Chat** | 💬 **Human bursts, debounce, stickers & reactions** | 🫀 **Emotion decay, BodyState & Conflict/Repair** |
| 📷 **Face-consistent AI selfies** (**13 image backends**, incl. ComfyUI PuLID/InstantID) | 🌆 **Structured 24h life + side-cast + mini-arcs** | ⏰ **Smart Proactive Gate + D-Reflection** |
| 🎙️ **Two-way voice & Thai voice surprises** (ElevenLabs / Edge / local faster-whisper + Piper·Kokoro) | 🧩 **Attunement, Narrative Arcs & Soul Crystallization** | 📌 **Pin-protected Photo Throwbacks & Couple Rituals** |

---

## 📋 CLI Commands

| Command | Description |
|---------|-------------|
| `herandhim onboard` | Interactive first-time setup wizard (LLM, language, companion, channels) |
| `herandhim start` | Start the daemon (Web dashboard + LINE/Telegram + schedulers; `-f` for foreground) |
| `herandhim stop` / `status` | Stop or inspect the running daemon |
| `herandhim chat` | Interactive terminal chat (foreground) |
| `herandhim doctor` | Run preflight checks (`--json` supported) for config, keys, channels, and logs |
| `herandhim storage status` | Inspect SQLite DB size, row counts, and retention settings |
| `herandhim storage prune [--dry-run]` | Prune expired events/turns & unpinned old photos (preserves `pinned: true`) |
| `herandhim service install \| uninstall \| status` | Manage Windows Task Scheduler logon task (no Admin required) |

---

## 💬 LINE, Telegram & Web Setup

1. **Web Dashboard (`http://127.0.0.1:7788`):** Includes 7 tabs (`Dashboard`, `Chat`, `Tools`, `Memories`, `Moments`, `Settings`, `Integrations`) plus live `LifeSim` activity, 4-stage bonding progress, pin-toggle on album photos, and hot-reloaded settings.
2. **LINE Messaging API:**
   - Configure `Channel Secret`, `Channel Access Token`, optional `Allowed User IDs`, and `Public HTTPS Base URL` in the **Integrations** tab or `herandhim.json` under `channels.line`.
   - Expose your local server over HTTPS (e.g., Cloudflare Tunnel `cloudflared tunnel --url http://127.0.0.1:7788` or `ngrok http 7788`) and set your LINE Developers Webhook URL to `https://<your-domain>/webhook/line`.
   - `Public HTTPS Base URL` enables sending generated selfies and audio replies via `/media/line/{token}`.
3. **Telegram:** Paste your `@BotFather` token in Onboarding or the **Integrations** tab.

---

## ⚙️ Configuration

All runtime data lives under `~/.herandhim/` (or `HERANDHIM_HOME`):

```
~/.herandhim/
├── herandhim.json           # main config (see herandhim.example.json)
├── herandhim.pid            # daemon PID
├── daemon.log               # daemon log
└── context/
    ├── soul/SOUL.md         # core personality + crystallized highlights
    ├── persona/             # persona.md + appearance.md (selfie look)
    ├── profile/PROFILE.md   # life background
    ├── calendar/            # today_plan.json + today_plan.md
    ├── memory/              # MEMORY.md, emotional graph, conflicts, arcs, culture, reflex diary
    ├── knowledge/           # knowledge base (RAG)
    ├── photos/              # selfie & shared album + reference/ portraits
    ├── skills/              # user-defined skills
    └── logs/                # per-day conversation logs
```

Key `herandhim.json` sections added in Komorebi AI (see [`herandhim.example.json`](herandhim.example.json) for full defaults):

```jsonc
{
  "agent": { "language": "th", "idleOnlyCompaction": true },
  "relationship": { "startMode": "just_met", "pacing": "balanced", "conflictSensitivity": "realistic" },
  "life": { "busyMode": true, "humanImperfection": true },
  "proactive": { "enabled": true, "maxDaily": 6, "quietStart": 0, "quietEnd": 8, "dReflection": true },
  "channels": {
    "line": {
      "channelSecret": "...",
      "channelAccessToken": "...",
      "publicBaseUrl": "https://your-tunnel.trycloudflare.com",
      "monthlyPushCap": 180,
      "textDebounceSec": 1.8,
      "imageDebounceSec": 2.5,
      "burstMode": "economy",
      "sendStickers": true
    }
  },
  "web": { "host": "127.0.0.1", "port": 7788, "textDebounceSec": 1.5, "burstPacing": true },
  "tts": { "provider": "auto", "voiceSurprise": true, "voiceSurpriseCooldownHours": 24, "voiceSurpriseMaxChars": 220 },
  "isolation": { "perGroup": false }
}
```

<details>
<summary>Vision, Voice (STT/TTS), Memory &amp; 13 Image Backends</summary>

- **Vision quota guard:** Configure `llm.vision` (or set a Gemini key) so only turns with new images route to the Vision model; historical images collapse to text summaries so regular text turns immediately return to your primary LLM.
- **Voice (STT / TTS):** Deepgram or local `faster-whisper` (`pip install "herandhim[stt-local]"`); ElevenLabs, Edge TTS (incl. Thai voices), or local `piper` / `kokoro` (`pip install "herandhim[tts-local]"` + `ffmpeg` on PATH).
- **13 Selfie Backends:** `pollinations` (keyless), `gemini`, `openrouter`, `openai`, `bfl`, `seedream`, `fal`, `replicate`, `stability`, `dashscope`, `comfyui` (supports `flux-pulid` / `sdxl-instantid` local face consistency), `sdwebui`, and `custom`.
- **Memory & Compaction:** Write-time consolidation + optional overnight consolidation + idle-only structured compaction + `pinned: true` protection on throwback photos.

</details>

---

## 🧠 Supported LLMs

**16 providers.** Set one key and it's auto-detected (`HERANDHIM_<PROVIDER>_API_KEY`),
or pin it with `HERANDHIM_LLM_PROVIDER`. Two run **fully local** — no key, no cloud.

| Provider | Key env var | Default model |
|----------|-------------|---------------|
| **DeepSeek** | `HERANDHIM_DEEPSEEK_API_KEY` | `deepseek-chat` |
| **OpenAI** | `HERANDHIM_OPENAI_API_KEY` | `gpt-4o-mini` |
| **Claude (Anthropic)** | `HERANDHIM_CLAUDE_API_KEY` | `claude-sonnet-4-20250514` |
| **Gemini (Google)** | `HERANDHIM_GEMINI_API_KEY` | `gemini-2.5-flash` |
| **OpenRouter** | `HERANDHIM_OPENROUTER_API_KEY` | `deepseek/deepseek-chat` |
| **Grok (xAI)** | `HERANDHIM_GROK_API_KEY` | `grok-3` |
| **Kimi (Moonshot)** | `HERANDHIM_KIMI_API_KEY` | `moonshot-v1-128k` |
| **GLM (Zhipu)** | `HERANDHIM_GLM_API_KEY` | `glm-4-flash` |
| **Qwen (Alibaba)** | `HERANDHIM_QWEN_API_KEY` | `qwen-plus` |
| **Mistral** | `HERANDHIM_MISTRAL_API_KEY` | `mistral-large-latest` |
| **Groq** | `HERANDHIM_GROQ_API_KEY` | `llama-3.3-70b-versatile` |
| **Together** | `HERANDHIM_TOGETHER_API_KEY` | `meta-llama/Llama-3.3-70B-Instruct-Turbo` |
| **SiliconFlow** | `HERANDHIM_SILICONFLOW_API_KEY` | `deepseek-ai/DeepSeek-V3` |
| **Ollama** 🏠 local | *none* | `llama3.1` |
| **LM Studio** 🏠 local | *none* | your loaded model |
| **Custom** | `HERANDHIM_CUSTOM_API_KEY` | any OpenAI-compatible endpoint |

---

## 📁 Project layout

```
komorebi-ai/
├── herandhim/
│   ├── main.py                      # CLI entry point (onboard, start, chat, doctor, storage, service)
│   ├── onboard.py                   # interactive setup wizard
│   ├── companion.py                 # companion identity & localization choices
│   ├── config.py                    # dynamic HERANDHIM_HOME config loader
│   ├── daemon.py / windows_service.py / doctor.py / server.py / session_manager.py
│   ├── core/
│   │   ├── agent.py                 # reasoning loop, Static/[[VOLATILE]] prompt budget, sidecar dispatch
│   │   ├── turn_sidecar.py          # unified post-turn structured extraction
│   │   ├── emotion_state.py / body_state.py / reflex.py
│   │   ├── life_sim.py / life_world.py / proactive_state.py
│   │   ├── attunement.py / co_experience.py / thought_of_you.py / first_meet.py
│   │   ├── thai_style.py / lang.py / culture.py / humanize.py / safety.py / say_vs_do.py
│   │   ├── jsonl_utils.py / storage.py / stt.py / tts.py / tools.py
│   │   ├── llm/                     # provider adapters + vision routing guard
│   │   ├── memory/                  # emotional_graph, conflict, milestones, narrative_arcs,
│   │   │                            # soul_crystallization, couple_culture, consolidation, manager
│   │   ├── retrieval/               # BM25 + dense + RRF + reranker
│   │   └── image_gen/               # selfie pipeline (13 backends) + pin-protected photo_album
│   ├── channels/
│   │   ├── line_bot.py              # LINE Messaging API (debounce, bursts, media, voice, stickers, quota)
│   │   └── telegram_bot.py          # Telegram bot
│   ├── scheduler/
│   │   ├── planner.py / proactive.py / cron.py / selfie_task.py / wishlist.py / overnight.py / heartbeat.py
│   ├── web/                         # FastAPI dashboard (app.py, sanctum_api.py, static/index.html)
│   ├── data/holidays/TH.json        # Thai holiday calendar
│   └── templates/                   # soul, persona, profile, skills, comfyui workflows
├── tests/                           # 34 pytest modules (645 tests)
├── docs/plans/                      # Roadmaps & implementation plans (ROADMAP.md, ROADMAP_REALISM.md, etc.)
├── docs/bug-hunt/BUG_LEDGER.md      # 6-round stabilization & convergence ledger
├── pyproject.toml
└── LICENSE                          # AGPL-3.0
```

---

## 🛠️ Development & Testing

```bash
git clone https://github.com/PhongsathonDev/komorebi-ai.git
cd komorebi-ai
python -m venv .venv
# activate .venv, then:
pip install -e .
pip install pytest ruff
python -m compileall -q herandhim tests
ruff check herandhim/ tests/
pytest tests/ -v --tb=short
```

---

## 🛡️ Safety & responsible self-hosting

Komorebi AI is a **relationship-simulation engine for adults (18+)** — an emotional-companionship project, not an adult-content generator. Everything the companion says is generated fiction: it is not a person, and not a substitute for professional help.

- **Crisis safety (`herandhim/core/safety.py`):** Always enabled ahead of persona immersion — detects acute distress in Thai, English, and Chinese and responds with real helpline resources (including Thai Mental Health Hotline **1323** and Samaritans Thailand **02-113-6789**).
- **Image content guard (`herandhim/core/image_gen/guard.py`):** Blocks illegal/unsafe generation at the chokepoint.
- **Dashboard & shell security:** Binds to `127.0.0.1` by default, enforces `web.accessToken` when exposed off-loopback, and disables `tools.runCommand` by default when exposed.

See **[SAFETY.md](SAFETY.md)** and **[SECURITY.md](SECURITY.md)** for full details.

---

## 📄 License & Attribution

[AGPL-3.0](LICENSE) — free to self-host, modify, and share.
Forked from **[HerAndHim](https://github.com/ericwang915/HerAndHim)** by Eric Wang. If you run a modified version as a service for others, you must open-source your modifications under AGPL-3.0.
