# How it works

This describes the behaviour implemented in `sniper.py`. Defaults and flags match the script; see `README.md` for usage.

## Startup

1. Load config from CLI flags and matching `SNIPER_*` environment variables. The API token comes only from `HETZNER_API_TOKEN`.
2. Create the state directory (`--dir`, default `./sniper-state`) and take an exclusive `fcntl` lock on `sniper.lock` so two local processes sharing that directory cannot run at once.
3. If `status.json` already has `"state": "bought"` (or `"stopped_error"`), exit without creating another server.
4. Unless `--dry-run` with no token, validate against the API: configured server types exist, image resolves, SSH keys resolve, and no server already uses the configured unique name.
5. Enter the main loop.

`--dry-run` without a token prints the resolved config as JSON and exits. With a token, GETs still run but every `POST /servers` is suppressed.

## Polling loop

Two timers run in the same process:

| Path | Default interval | What it does |
|------|------------------|--------------|
| Flag poll | `--flag-interval` = 5 s | `GET /server_types`, read per-location `available` flags, try create only for pairs that are available (and under `--max-hourly-eur` if set) |
| Blind round | `--interval` = 30 s | Try `POST /servers` for each type/location in priority order even when flags say unavailable |

Priority order is **server types first, then locations**. Example: `--server-types cax41,cx53 --locations nbg1,fsn1,hel1` tries all `cax41` locations before any `cx53` location.

Optional phase-2 types (`--phase2-types`) are appended to the type list after `--phase2-after` seconds (default 43200 = 12 hours).

Disable blind rounds with `--no-blind` to create only when availability flags are true.

## Single-purchase handling

The script is built to create **one** server with **one** configured name:

- Before every create, it looks up that name via `GET /servers?name=...`.
- On success it writes `"state": "bought"` to `status.json` (with server id, type, location, IPv4/IPv6) and exits.
- A Hetzner `uniqueness_error` is treated as already bought after a name lookup.
- Before `POST /servers`, it writes a `create_pending` marker. If the POST fails with a network/timeout error (`status` 0), it does not create again until a clean name lookup shows whether the server exists.
- The `fcntl` lock covers one machine and one `--dir`. Two machines, or two runners with different names, can still each buy a server.

## Rate limits

Hetzner responses may include `RateLimit-Remaining`. On HTTP 429 they may include `Retry-After`.

- When remaining drops below `--rl-low` (default 300): flag polls slow to `--flag-interval-slow` (default 30 s) and blind rounds pause.
- When remaining is at or above `--rl-recover` (default 400): normal pace resumes.
- On HTTP 429: sleep for `Retry-After`, clamped between 5 and 300 seconds.

## What a create request sends

A create body includes name, server type, location, image, SSH keys, a `created_by=hetzner-sniper` label, `public_net` with IPv4 and IPv6 enabled, and `start_after_create: true`. It does not send cloud-init user data, firewalls, or private networks. The script does not send email, Telegram, Slack, or webhook notifications.

## State files

Under `--dir` (default `./sniper-state`):

- `status.json` — current state (`bought`, `stopped_error`, attempts, errors, optional `create_pending`)
- `sniper.log` — append-only log
- `sniper.lock` — exclusive lock file
- `started_at`, `attempts` — helpers for phase-2 timing and attempt counts

Do not commit these files or any API token.
