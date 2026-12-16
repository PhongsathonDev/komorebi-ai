# Identity editing

Identity editing lets a user inspect and customize the companion's `SOUL.md` and `persona.md` directly and persist those edits across subsequent reads.

## Sub-features

- `identity-read` returns `soul`, `persona`, `toolsNotes`, `indexContent`, and available `tools`.
- `identity-save-soul` overwrites `context/soul/SOUL.md` and reloads agent identity.
- `identity-save-persona` overwrites `context/persona/persona.md` and reloads agent identity.

## How to get to it (user POV)

- Open the Settings / Identity editor in the web dashboard (`#tab-settings`).
- Call `GET /api/identity`, `POST /api/identity/soul`, and `POST /api/identity/persona`.

## Driving it with control_komorebi

Preconditions:

- Instance launched with `control_komorebi.py launch --run-id <run_id>`.
- `control_komorebi.py doctor --run-id <run_id>` returns `"ok": true`.

- **Read initial identity state.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/identity --run-id <run_id> --out .verification-evidence/<run_id>/identity-before.json`.
  Status is `200` and `body.tools` is a non-empty array.
- **Update SOUL.md.** Save custom Thai soul text:
  Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api POST /api/identity/soul --run-id <run_id> --json "{\"content\":\"# Komorebi Soul\\nเธอเป็นแฟนสาวสายอ้อนและชอบชวนคุย\"}" --out .verification-evidence/<run_id>/save-soul.json`.
  Status is `200` and `body.ok` is `true`.
- **Update persona.md.** Save custom Thai persona text:
  Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api POST /api/identity/persona --run-id <run_id> --json "{\"content\":\"เธอชื่อโคมิ อยู่กรุงเทพฯ ชอบกินชาบู\"}" --out .verification-evidence/<run_id>/save-persona.json`.
  Status is `200` and `body.ok` is `true`.
- **Confirm persistence.** Re-read `/api/identity`:
  Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/identity --run-id <run_id> --out .verification-evidence/<run_id>/identity-after.json`.
  Status is `200`, `body.soul` contains `"แฟนสาวสายอ้อน"`, and `body.persona` contains `"ชอบกินชาบู"`.

## Gotchas

- Sending empty or whitespace-only `content` returns HTTP `400` (`Content cannot be empty.`).
- On Windows PowerShell, write non-ASCII (Thai) JSON payloads to a UTF-8 file and pass `--json @payload.json` so shell argument encoding does not corrupt Thai text.
- Do not drive `POST /api/setup/companion` after editing `SOUL.md` or `persona.md` unless you intend to regenerate and overwrite those files.
- If `context/persona/appearance.md` exists, `GET /api/identity` returns `appearance.md` first alphabetically instead of `persona.md`.
