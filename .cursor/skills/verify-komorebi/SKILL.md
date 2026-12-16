---
name: verify-komorebi
description: "Drive and verify Komorebi AI (HerAndHim fork) end-to-end across its FastAPI web dashboard, REST/WebSocket API, and CLI with isolated per-run state and proof artifacts. Use when verifying companion setup, Thai localization, identity persistence, access-token security, or CLI commands."
---

# Verify Komorebi AI

Scripted verification harness for **Komorebi AI** (Python package `herandhim`). Every run launches an isolated FastAPI web dashboard + CLI workspace against a disposable `HERANDHIM_HOME` so concurrent or repeated runs never touch `~/.herandhim/`.

Read [`features/README.md`](features/README.md) before driving a feature, then follow the matching feature file.

## Launch

Start an isolated instance bound to `127.0.0.1` on a free port with Telegram bots disabled (`HERANDHIM_BOTS_DISABLED=1`):

```bash
python .cursor/skills/verify-komorebi/scripts/control_komorebi.py launch --run-id <run_id>
```

> **Windows / Job-Object runners:** If your command runner terminates child processes when a synchronous command exits, pass `--serve` and run it as a background daemon (`IsDaemon: true`):
> ```bash
> python .cursor/skills/verify-komorebi/scripts/control_komorebi.py launch --serve --run-id <run_id>
> ```
> `--serve` prints the same ready JSON once `/healthz` and `/api/status` are up, then stays alive until `cleanup --run-id <run_id>` stops the tracked PID.

Optional flags:
- `--port <port>` — bind a specific loopback port (defaults to an ephemeral free port).
- `--token <secret>` — enable `HERANDHIM_WEB_ACCESS_TOKEN` auth gating on `/api/*` and `/ws/chat`.

What `launch` does:
1. Resolves `.venv\Scripts\python.exe` (Windows) or `.venv/bin/python` (POSIX), falling back to `sys.executable`.
2. Creates a clean disposable directory at `<temp>/komorebi-verify-<run_id>`.
3. Starts `<python> -m herandhim start --foreground` with a closed `stdin` pipe (so `sys.stdin.isatty()` is `False` even on Windows where `NUL` reports as a TTY, booting cleanly into non-TTY setup mode without an LLM key).
4. Waits until **both** `GET /healthz` returns `200` and `GET /api/status` returns `200` JSON (up to 30s).
5. Records PID, port, `base_url`, and `home_dir` in `.verification-state/<run_id>.json` (and `.verification-state/latest.json`).

If two instances run side by side, give each its own `--run-id` (each gets its own ephemeral port and temp `HERANDHIM_HOME`). Never drive an instance whose state file was not created by `launch`.

## Doctor

Run this read-only check before driving any feature, or whenever behavior looks wrong:

```bash
python .cursor/skills/verify-komorebi/scripts/control_komorebi.py doctor --run-id <run_id>
```

Doctor checks:
- Tracked PID is still alive.
- Disposable `HERANDHIM_HOME` directory exists.
- `GET /healthz` returns `200`.
- `GET /api/status` returns `200` valid JSON (with `Authorization: Bearer <token>` if configured).

Exit code `0` means the instance is healthy and ready to drive.

## Drive

Use the harness subcommands rather than inventing ad-hoc curl or background scripts:

- **Drive HTTP APIs** (`GET`, `POST`, `DELETE`):
  ```bash
  python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/setup/options --run-id <run_id>
  python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api POST /api/setup/companion --json @payload.json --run-id <run_id>
  ```
  `api` automatically attaches `Authorization: Bearer <token>` from the run state unless `--no-auth` or `--token <other>` is passed.

- **Drive CLI subcommands** (against the run's isolated `HERANDHIM_HOME`):
  ```bash
  python .cursor/skills/verify-komorebi/scripts/control_komorebi.py cli --run-id <run_id> -- storage status
  ```

- **Drive the Browser UI** (if verifying DOM/WebSocket rendering in a browser subagent or Playwright):
  - Navigate to `base_url` reported by `launch`.
  - Stable UI tab handles in `herandhim/web/static/index.html`: `#tab-dashboard`, `#tab-chat`, `#tab-tools`, `#tab-memories`, `#tab-moments`, `#tab-settings`, `#tab-integrations`.

Follow the step-by-step recipes in [`features/`](features/README.md).

## Evidence

Save proof artifacts under `.verification-evidence/<run_id>/` using `--out`:

```bash
python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/identity --run-id <run_id> --out .verification-evidence/<run_id>/identity.json
```

Proof standards:
- Drive real user-facing endpoints and CLI commands — never call internal Python setters directly to fake state.
- Capture both the mutating response (`POST`) **and** a separate read-only confirmation (`GET /api/setup/companion`, `GET /api/identity`, or CLI stdout/stderr/exit code).
- Verify side effects on disk (e.g., `SOUL.md` / `persona.md` populated) through `GET /api/identity`.
- For access-control checks, capture both the rejected unauthenticated call (`401`) and the authenticated call (`200`).
- Proof artifacts in `.verification-evidence/` survive `cleanup`.

## Cleanup

Always tear down the run after finishing (and after any failed iteration):

```bash
python .cursor/skills/verify-komorebi/scripts/control_komorebi.py cleanup --run-id <run_id>
```

Cleanup:
- Terminates **only** the PID recorded in `.verification-state/<run_id>.json` (never kills by process name).
- Deletes the disposable `<temp>/komorebi-verify-<run_id>` directory and `.verification-state/<run_id>.json`.
- Preserves `.verification-evidence/<run_id>/` intact.

## Helpers

- [`scripts/control_komorebi.py`](scripts/control_komorebi.py) — stdlib-only Python 3.10+ harness (`launch`, `doctor`, `api`, `cli`, `cleanup`).
  - Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py --help` to inspect all flags.
