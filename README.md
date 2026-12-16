# Hetzner Cloud server sniper

**hetzner-sniper** is a single-file Python script that watches for a sold-out Hetzner Cloud server type, such as `CAX41` or `CX53`, and creates **exactly one** server as soon as that type can be ordered again. It uses only the Python standard library and talks to the official [Hetzner Cloud API](https://docs.hetzner.cloud/).

It was first used to buy a sold-out `CAX41` when capacity came back (one purchase after hundreds of polls).

> [!WARNING]
> **This tool creates a real, billable server.** When it finds stock, it orders the server on your Hetzner account without asking again, and Hetzner starts billing it. Always start with `--dry-run`, consider a price cap with `--max-hourly-eur`, and delete the server in the Hetzner Console or through the API when you no longer need it.

## What it does

1. Reads your Hetzner API token from the `HETZNER_API_TOKEN` environment variable (never from the command line).
2. Takes an exclusive lock in the state directory (`--dir`) so two local processes cannot run at once.
3. Checks the server type, image and SSH key against the API before it starts waiting.
4. Polls `GET /server_types`, which reports for each location whether a type is available (every 5 seconds by default). When a wanted type/location pair is available, it tries to create the server there, in your priority order.
5. By default, also runs "blind" create rounds every 30 seconds. These try `POST /servers` even when the availability flags say the type is unavailable, which can help when the flags lag behind real stock. Turn them off with `--no-blind`.
6. Optionally adds fallback server types after a delay (for example, try `CX53` if `CAX41` has not appeared after 12 hours).
7. Before every create, checks that no server with your chosen unique name exists yet, so it stops after one server.
8. Writes `status.json` and `sniper.log` to the state directory and exits when the server is bought or found.

It does **not** send notifications (no email, Telegram, Slack or webhook). Check `status.json` or the log to see whether it succeeded.

For the polling loop, blind rounds, single-purchase handling and rate limits in more detail, see [`docs/how-it-works.md`](docs/how-it-works.md).

## Supported server types and locations

- **Server types:** any Hetzner Cloud server type name that your project can see, passed with `--server-types` in priority order. The default is `cax41`. The script stops at startup if a type name is unknown.
- **Fallback types:** `--phase2-types` adds more types after `--phase2-after` seconds (default 43200, which is 12 hours).
- **Locations:** Hetzner location codes passed with `--locations` in priority order. The default is `nbg1,fsn1,hel1` (Nuremberg, Falkenstein, Helsinki). Other locations, such as `ash` or `hil`, can be listed too, but only if the server type is offered there.
- **Order of attempts:** server types first, then locations. With `--server-types cax41,cx53 --locations nbg1,fsn1,hel1`, it tries `cax41` in nbg1, fsn1 and hel1 before `cx53` in nbg1.

## Requirements

- Python 3.9 or newer, standard library only (no `pip install`)
- Linux, macOS or another Unix-like system. The single-instance lock uses `fcntl`, which is not available on native Windows; use WSL there.
- A Hetzner Cloud project API token with **read and write** permission, because the script creates servers
- At least one SSH key already uploaded to that Hetzner project (referred to by name or ID)

## Setup

```bash
git clone https://github.com/tjazerzen/hetzner-sniper.git
cd hetzner-sniper
export HETZNER_API_TOKEN='your-token-here'   # never commit this; never put it on the CLI
```

The script does not read `.env` files on its own. If you keep the token in a local `.env`, load it yourself (`.env` is gitignored).

## Dry run first

Check the configuration without a token. This prints the resolved settings and exits:

```bash
python3 sniper.py --dry-run \
  --name my-sniper-box \
  --server-types cax41 \
  --ssh-key my-laptop \
  --locations nbg1,fsn1,hel1
```

Check against the live API without creating anything. `--dry-run` never sends `POST /servers`:

```bash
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

## Example: buy a CAX41, with CX53 as a fallback after 12 hours

```bash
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

When it succeeds, `sniper-state/status.json` contains `"state": "bought"` and the server's ID, type, location and IP addresses. After that, the script refuses to start again until you remove that status file.

To keep it running after you log out, start it with `nohup`, `tmux` or a systemd service.

## Options

| Flag | Environment variable | Meaning |
|------|----------------------|---------|
| (required for live runs) | `HETZNER_API_TOKEN` | API token (environment only) |
| `--name` | `SNIPER_NAME` | Unique server name to create (required) |
| `--server-types` | `SNIPER_SERVER_TYPES` | Server types in priority order (default `cax41`) |
| `--phase2-types` | `SNIPER_PHASE2_TYPES` | Extra types tried after the delay |
| `--phase2-after` | `SNIPER_PHASE2_AFTER` | Seconds before phase-2 types are included (default 43200 = 12 h) |
| `--locations` | `SNIPER_LOCATIONS` | Locations in priority order (default `nbg1,fsn1,hel1`) |
| `--image` | `SNIPER_IMAGE` | Image name or ID (default `ubuntu-24.04`) |
| `--ssh-key` | `SNIPER_SSH_KEYS` | SSH key name or ID (repeat the flag, or comma-separate in the variable) |
| `--max-hourly-eur` | `SNIPER_MAX_HOURLY_EUR` | Skip type/location pairs whose net hourly price is above this (EUR) |
| `--dir` | `SNIPER_DIR` | State and log directory (default `./sniper-state`) |
| `--dry-run` | `SNIPER_DRY_RUN=1` | Never create a server |
| `--no-blind` | | Only create when the availability flags say the type is available |
| `--interval` | `SNIPER_INTERVAL` | Seconds between blind rounds (default 30) |
| `--flag-interval` | `SNIPER_FLAG_INTERVAL` | Seconds between availability polls (default 5) |

Run `python3 sniper.py --help` for all options, including rate-limit tuning and the HTTP timeout.

## How it avoids buying two servers

- **On one machine:** an exclusive `fcntl` lock on `sniper.lock`.
- **In the project:** Hetzner requires unique server names within a project. The script always uses one configured name, checks for it before every create, and treats a `uniqueness_error` as "already bought".
- **After a timeout:** if a create request fails with a network error, the result is unknown. The script records a `create_pending` marker and does not create again until a lookup by name shows whether the server exists.
- **Not covered:** two machines, or two runners with different server names, can still each buy a server. Use one runner, one name and one token.

## Rate limits

Hetzner returns `RateLimit-Remaining` (and `Retry-After` on HTTP 429). The script:

- slows availability polls and pauses blind rounds when the remaining budget drops below `--rl-low` (default 300)
- returns to normal pace once the budget is at or above `--rl-recover` (default 400)
- waits on HTTP 429 for `Retry-After`, clamped between 5 and 300 seconds

Short `--flag-interval` values and blind rounds use up the quota faster. Prefer `--no-blind` if other automation shares the same token.

## FAQ

### How can I buy a Hetzner server when it is back in stock?
Run `sniper.py` with the server type you want, for example `--server-types cax41`. It keeps checking and creates one server when that type can be ordered again.

### Can it check Hetzner CAX41 or CX53 availability without buying anything?
Yes. Run it with `--dry-run`. With a token, it polls availability and logs each watched type/location pair as available or not, and logs what it would create, but it never creates a server.

### Which server types and locations does it support?
Any server type name your project can see, and any locations you list. Defaults: `cax41` in `nbg1`, `fsn1` and `hel1`.

### Does it cost money?
Running the script costs nothing, but a successful run creates a Hetzner server, which Hetzner bills. Use `--dry-run` first and `--max-hourly-eur` to skip type/location pairs above a net hourly price.

### Does it notify me when the server is bought?
No. It writes the result to `status.json` and `sniper.log` in the state directory and exits.

### Can it buy more than one server?
Not in one run. It creates one server with one name and then stops.

### Does it send cloud-init user data, firewalls or private networks?
No. It creates the server with the chosen name, type, location, image and SSH keys, with public IPv4 and IPv6 enabled.

### Does it run on Windows?
Not natively, because it uses `fcntl` for its lock. Use WSL or a Linux/macOS machine.

## Security

See [`SECURITY_AUDIT.md`](SECURITY_AUDIT.md) for the pre-publish audit, what was removed, and remaining risks. Do not commit tokens, logs or `sniper-state/`.

## License

MIT. Copyright (c) 2026 Tjaž Eržen. See [`LICENSE`](LICENSE).

Not affiliated with Hetzner Online GmbH.
