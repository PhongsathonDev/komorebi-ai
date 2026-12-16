# CLI storage management

CLI storage management lets a user inspect the local SQLite database size, retention counts, and run safe dry-run pruning against their `HERANDHIM_HOME`.

## Sub-features

- `storage-status` prints DB path, disk size, and event/turn row counts.
- `storage-prune-dry` simulates pruning without deleting rows.

## How to get to it (user POV)

- Run `herandhim storage status` or `herandhim storage prune --dry-run` in a terminal.

## Driving it with control_komorebi

Preconditions:

- Instance launched with `control_komorebi.py launch --run-id <run_id>` (sets the isolated `HERANDHIM_HOME`).
- `control_komorebi.py doctor --run-id <run_id>` returns `"ok": true`.

- **Inspect storage status.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py cli --run-id <run_id> --out .verification-evidence/<run_id>/cli-storage-status.json -- storage status`.
  Exit code is `0` and `stdout` includes `DB:`, `EVENTS`, and `TURNS`.
- **Run dry-run prune.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py cli --run-id <run_id> --out .verification-evidence/<run_id>/cli-storage-prune-dry.json -- storage prune --dry-run`.
  Exit code is `0` and `stdout` contains `[DRY-RUN] would delete`.

## Gotchas

- Running `python -m herandhim ...` directly without `control_komorebi.py cli` hits your real `~/.herandhim/` directory instead of the isolated verification home.
- Do not pass `--no-dry-run` (omit `--dry-run`) during verification unless you specifically intend to mutate rows in the disposable DB.
