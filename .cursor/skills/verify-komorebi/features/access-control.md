# Access control

Access control gates `/api/*` and `/ws/chat` behind a shared access token (`HERANDHIM_WEB_ACCESS_TOKEN` / `web.accessToken`) while leaving `/healthz` and `/api/access/*` public for unlocking.

## Sub-features

- `auth-status` reports `required` and `authenticated` state on `/api/access/status`.
- `auth-reject` returns `401` on `/api/status` when no token is presented.
- `auth-bearer` accepts `Authorization: Bearer <token>` on gated routes.
- `auth-unlock` validates `{token}` on `POST /api/access/unlock` and rejects wrong tokens with `401`.

## How to get to it (user POV)

- Open `/` in a browser when `web.accessToken` is set and enter the token in the unlock prompt.
- Call `/api/access/status`, `/api/access/unlock`, and `/api/access/lock` or send `Authorization: Bearer <token>`.

## Driving it with control_komorebi

Preconditions:

- Launch with a token of at least 16 characters: `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py launch --run-id <run_id> --token komorebi-verify-secret-token`.
- `control_komorebi.py doctor --run-id <run_id>` returns `"ok": true`.

- **Check unauthenticated access status.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/access/status --no-auth --run-id <run_id> --out .verification-evidence/<run_id>/access-status-anon.json`.
  Status is `200`, `body.required` is `true`, and `body.authenticated` is `false`.
- **Confirm gated endpoint rejects anonymous caller.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/status --no-auth --run-id <run_id> --out .verification-evidence/<run_id>/status-unauth.json`.
  Status is `401` and `body.authRequired` is `true`.
- **Reject invalid unlock token.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api POST /api/access/unlock --no-auth --run-id <run_id> --json "{\"token\":\"wrong-token\"}" --out .verification-evidence/<run_id>/unlock-bad.json`.
  Status is `401` and `body.ok` is `false`.
- **Accept valid unlock token and Bearer access.** Run `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api POST /api/access/unlock --no-auth --run-id <run_id> --json "{\"token\":\"komorebi-verify-secret-token\"}" --out .verification-evidence/<run_id>/unlock-ok.json` and `python .cursor/skills/verify-komorebi/scripts/control_komorebi.py api GET /api/status --run-id <run_id> --out .verification-evidence/<run_id>/status-auth.json`.
  Both return `200`, `unlock-ok` has `body.ok == true`, and `status-auth` returns the status object.

## Gotchas

- Loopback launches **without** `--token` intentionally allow unauthenticated local access; always pass `--token` when verifying access control.
- Tokens shorter than 16 characters still work but trigger a warning in `server.log`.
