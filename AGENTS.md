# AGENTS.md

Facts for coding agents working in or reading this repository.

## What this is

`sniper.py` is a single-file, stdlib-only Python script. It polls the Hetzner Cloud API for server-type availability and creates **exactly one** server when a configured type/location can be ordered. Default type is `cax41`; default locations are `nbg1`, `fsn1`, `hel1`.

## Cost warning

A live run creates a real, billable Hetzner Cloud server on the account behind the API token. Prefer `--dry-run` before any live run. Do not invent notification hooks or multi-buy behaviour that the script does not implement.

## Token

The API token is read only from the environment variable `HETZNER_API_TOKEN`. Never put the token on the command line, in committed files, or in logs.

## How to run (safe checks)

Dry-run without a token (prints resolved config and exits):

```bash
python3 sniper.py --dry-run \
  --name my-sniper-box \
  --server-types cax41 \
  --ssh-key my-laptop \
  --locations nbg1,fsn1,hel1
```

Built-in checks and unit tests (no token, no network for `--self-test`):

```bash
python3 sniper.py --self-test
python3 -m unittest test_sniper.py
```

See `README.md` for live-run examples and the full options table. See `docs/how-it-works.md` for the polling loop, blind rounds, single-purchase handling, and rate limits.

## Platform note

The single-instance lock uses `fcntl` (`sniper.lock` under `--dir`). That is not available on native Windows; use WSL or another Unix-like system.

## Do not commit

- `HETZNER_API_TOKEN` or any real token
- `.env` / `.env.*` (gitignored)
- Runtime state under `./sniper-state/` (or whatever `--dir` is set to): `status.json`, `sniper.log`, `sniper.lock`, `started_at`, `attempts`
- Private keys (`*.pem`, `id_rsa*`)

## Scope of changes

Unless the task explicitly asks otherwise, treat this as a documentation and tooling repo around one script: do not change `sniper.py` behaviour, do not add dependencies, and do not commit secrets.
