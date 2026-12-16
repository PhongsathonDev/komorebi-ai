# Komorebi AI verification map

This directory is the maintained source for verifying the user-facing behavior of **Komorebi AI**. Read this index before driving the app, then follow the matching feature file.

## Baseline preconditions

- Launch an isolated instance via `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py launch --run-id <run_id>`.
- Do not share `HERANDHIM_HOME` across runs; `launch` creates `<temp>/komorebi-verify-<run_id>` with `HERANDHIM_BOTS_DISABLED=1`.
- Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py doctor --run-id <run_id>` and require `"ok": true` before driving features.
- Never drive an instance that was not started by `control_komorebi.py launch`.

## Driving conventions

- Start every feature recipe from a freshly launched run unless its preconditions require `--token` or seeded choices.
- Treat every command and JSON payload as literal.
- Drive HTTP routes through `control_komorebi.py api` and CLI subcommands through `control_komorebi.py cli -- <args>`.
- Save proof outputs under `.verification-evidence/<run_id>/` with `--out`.
- Run `control_komorebi.py cleanup --run-id <run_id>` after every run (pass or fail). Cleanup preserves `.verification-evidence/`.

## Proof and skip reporting

- Capture the mutating action and a read-only second view confirming persistence.
- API proof includes HTTP status, method, path, and response body saved to JSON.
- CLI proof includes command, `exit_code`, `stdout`, and `stderr` saved to JSON.
- Report any unreachable path with the attempted command and unmet precondition. Do not mark a skipped path as verified.

## Feature entry contract

Each feature file starts with an H1 title and one summary paragraph, followed by exactly four H2 sections in this order:

1. `Sub-features` — short IDs with one line per behavior.
2. `How to get to it (user POV)` — user entry points (dashboard UI, API, or CLI).
3. `Driving it with control_komorebi` — starts with `Preconditions:` and pairs each action with an exact command and observable result.
4. `Gotchas` — traps that can waste or invalidate a verification run.

## Features

- [Companion setup & Thai localization](./companion-setup.md) covers option discovery (`th`), saving wizard choices, and verifying generated Thai `SOUL.md` / `persona.md`.
- [Identity editing](./identity-editing.md) covers reading and editing `SOUL.md` and `persona.md` directly and verifying persistence.
- [Access control](./access-control.md) covers token-gated startup, `401` enforcement without credentials, Bearer auth, and `/api/access/unlock` + `/api/access/lock`.
- [CLI storage management](./cli-storage.md) covers `storage status` and `storage prune --dry-run` against isolated runtime data.
