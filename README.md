High level note: This is my agent's implementation of how I sniped for Hetzner cax 41 chip.

# Hetzner Cloud server sniper

A single-file, **stdlib-only** Python script that polls the [Hetzner Cloud API](https://docs.hetzner.cloud/) for server-type availability and creates **exactly one** server when stock returns.

It was originally used to buy a sold-out `CAX41` the moment capacity reappeared (one purchase after hundreds of polls). This public version is configured through environment variables and CLI flags so nothing personal or secret is hardcoded.

## What it does

1. Reads a Hetzner API token from `HETZNER_API_TOKEN` (environment only).
2. Takes an exclusive lock under `--dir` so two local processes cannot race.
3. Polls `GET /server_types` for per-location `available` flags (fast path).
4. Optionally runs “blind” create rounds on an interval (can help when flags lag).
5. Before every `POST /servers`, checks that no server already exists with your chosen **unique name**.
6. On ambiguous network errors after a POST, refuses further creates until a name check proves the name is still free (or finds the server and stops).
7. Writes `status.json` / logs under `--dir` and exits once the server is bought (or found).

## Cost warning

**This tool really creates a cloud server.** Hetzner bills servers **hourly** (you pay the lower of hourly accumulation vs monthly price for the period you keep it). A successful sniper run is a real charge on your account. Always start with `--dry-run`. Delete the server in the Hetzner console or API when you no longer need it.

## Requirements

- Python 3.9+ (uses only the standard library)
- A Hetzner Cloud project API token with permission to read server types/images/SSH keys and create servers
- At least one SSH key already uploaded to that project (name or id)

## Setup

```bash
export HETZNER_API_TOKEN='your-token-here'   # never commit this; never put it on the CLI
chmod +x sniper.py
```

Optional: copy values into a local `.env` that you load yourself (`.env` is gitignored). The script does **not** read `.env` files on its own.

## Dry-run first

Config check **without** a token (prints the resolved settings and exits):

```bash
python3 sniper.py --dry-run \
  --name my-sniper-box \
  --server-types cax41 \
  --ssh-key my-laptop \
  --locations nbg1,fsn1,hel1
```

Live GETs with POSTs suppressed (token required for validation against the API):

```bash
export HETZNER_API_TOKEN='your-token-here'
python3 sniper.py --dry-run \
  --name my-sniper-box \
  --server-types cax41 \
  --phase2-types cx53 \
  --phase2-after 43200 \
  --ssh-key my-laptop \
  --locations nbg1,fsn1,hel1 \
  --image ubuntu-24.04 \
  --max-hourly-eur 0.05 \
  --dir ./sniper-state
```

Built-in checks (no token, no network):

```bash
python3 sniper.py --self-test
python3 -m unittest test_sniper.py
```

## Example live run

```bash
export HETZNER_API_TOKEN='your-token-here'

python3 sniper.py \
  --name my-sniper-box \
  --server-types cax41 \
  --phase2-types cx53 \
  --phase2-after 43200 \
  --ssh-key my-laptop \
  --locations nbg1,fsn1,hel1 \
  --image ubuntu-24.04 \
  --interval 30 \
  --flag-interval 5 \
  --max-hourly-eur 0.05 \
  --dir ./sniper-state
```

When it succeeds, `sniper-state/status.json` has `"state": "bought"` and the script will refuse to start again until you remove that status file (after renaming or deleting the server if you intend another buy).

### Useful flags / env vars

| Flag | Env | Meaning |
|------|-----|---------|
| (required) | `HETZNER_API_TOKEN` | API token (env only) |
| `--name` | `SNIPER_NAME` | Unique server hostname |
| `--server-types` | `SNIPER_SERVER_TYPES` | Priority order, comma-separated |
| `--phase2-types` | `SNIPER_PHASE2_TYPES` | Extra types after the delay |
| `--phase2-after` | `SNIPER_PHASE2_AFTER` | Seconds before phase-2 types (default 12h) |
| `--locations` | `SNIPER_LOCATIONS` | Location priority |
| `--image` | `SNIPER_IMAGE` | Image name or id (default `ubuntu-24.04`) |
| `--ssh-key` | `SNIPER_SSH_KEYS` | Key name/id (repeat flag, or comma env) |
| `--max-hourly-eur` | `SNIPER_MAX_HOURLY_EUR` | Skip pairs above this net hourly EUR price |
| `--dir` | `SNIPER_DIR` | State/log directory (default `./sniper-state`) |
| `--dry-run` | `SNIPER_DRY_RUN=1` | Never POST `/servers` |
| `--no-blind` | | Only create when availability flags are true |
| `--interval` | `SNIPER_INTERVAL` | Blind-round period (seconds) |
| `--flag-interval` | `SNIPER_FLAG_INTERVAL` | Availability poll period |

## Rate-limit notes

Hetzner returns `RateLimit-Remaining` (and `Retry-After` on HTTP 429). The sniper:

- Tracks remaining budget and, below `--rl-low` (default 300), slows flag polls to `--flag-interval-slow` and **pauses blind rounds**
- Resumes normal pace once remaining is at/above `--rl-recover` (default 400)
- Sleeps on 429 using `Retry-After` (clamped between 5 and 300 seconds)

Aggressive `--flag-interval` values and blind rounds consume quota quickly. Prefer `--no-blind` if you are sharing the token with other automation.

## Single-purchase guarantees (and limits)

**Local process:** `fcntl` exclusive lock on `sniper.lock`.

**API / account:** Hetzner enforces unique server names per project. The sniper always uses one configured name, checks for it before every create, and treats `uniqueness_error` as “already bought.”

**Ambiguous POST:** After a network timeout, a `create_pending` marker is kept until a successful name lookup shows the name is free (or finds the server). Restarts resume that check before any new POST.

**Not covered:** two machines (or two projects’ tokens that should not both buy) without a shared lock can still race if they use **different** server names. Use one runner, one name, one token.

## Security

See [`SECURITY_AUDIT.md`](SECURITY_AUDIT.md) for the pre-publish audit, what was removed, and residual risks. Do not commit tokens, logs, or `sniper-state/`.

## License

MIT — Copyright (c) 2026 Tjaž Eržen. See [`LICENSE`](LICENSE).
