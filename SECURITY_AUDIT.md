# Security audit (pre-publish)

**Scope:** make this private Hetzner sniper repo safe to publish as a public open-source tool.  
**Date:** 2026-12-15  
**Auditor:** automated review of `sniper.py` and full git history, then remediation in this PR.

## Verdict: safe to make the repository public

Nothing in the current tree or git history blocks publishing:

- **No API tokens or other secrets** appear in `sniper.py` or in the sole historical commit (`196ba12` — “Initial import of Hetzner server sniper”).
- The token was already loaded from `HETZNER_API_TOKEN`; it was never hardcoded.
- Git author metadata (`Tjaž Eržen <erzen.tjaz@gmail.com>`) is intentional for an MIT-licensed project with that copyright holder; it is not a credential.

**You still must not publish** any local `sniper-state/`, `sniper.log`, `.env`, or shell history that ever contained a live token. Those paths are gitignored in this PR. Rotate the Hetzner token if it may have leaked outside git (chat logs, CI, screenshots).

---

## Findings

### Critical / high — personal identifiers (publish risk)

| Finding | Severity | Notes |
|---------|----------|--------|
| Hardcoded SSH key id `117565016` | High (privacy) | Account-specific; removed. Now `--ssh-key` / `SNIPER_SSH_KEYS`. |
| Hardcoded existing server id `179377772` | High (privacy) | Used for startup validation and a special-case skip in `mark_bought`. Removed entirely. |
| Hardcoded server name `tjaz-dev-32gb` | High (privacy) | Personal hostname; removed. Now `--name` / `SNIPER_NAME` (required). |
| Default path `/workspace/hetzner-sniper` | Medium | Environment-specific; default is now `./sniper-state`. |
| Docstring naming the personal host | Low | Generalized. |
| Hardcoded image ids `161547270` / `161547269` | Medium | Project/arch-specific numeric ids; replaced with image **name** default `ubuntu-24.04` (overridable). |

### High — double-purchase / money risk

| Finding | Severity | Notes |
|---------|----------|--------|
| Blind rounds + flag fast path both POST | Medium (mitigated) | Name uniqueness + pre-POST name check remain the core guarantee. Documented; `--no-blind` available. |
| Ambiguous POST (timeout) then another create | High | Original code checked by name after `st == 0` (good). Hardened further with a persisted `create_pending` marker cleared only after a clean “name free” GET (or after finding the server). Restarts resolve pending before any new POST. |
| Restart after `"bought"` | Low | Already refused restart on terminal status; kept and documented. |
| `EXISTING_DEV` skip in `mark_bought` | Medium (logic smell) | Could ignore a matching id; removed with the personal server id. |
| Multi-host runners | Medium (residual) | `fcntl` lock is local only. Two hosts with different `--name` values can buy two servers. Documented; not fully preventable in a single-file client. |
| No price cap | Medium | Added `--max-hourly-eur` / `SNIPER_MAX_HOURLY_EUR` using net hourly prices from `/server_types`. |

### Medium — token leakage / logging

| Finding | Severity | Notes |
|---------|----------|--------|
| Token only in `Authorization` header | OK | Never printed intentionally. |
| Exception / error body logging | Medium | Network errors and HTTP bodies could theoretically echo request material. Added `redact()` for the token and `Bearer …` patterns on all log/error paths. |
| CLI token | Medium | No `--token` flag; token is env-only so it stays out of process lists that copy argv (still visible to the same uid via `/proc/.../environ` — normal for env secrets). |

### Medium — filesystem / process hygiene

| Finding | Severity | Notes |
|---------|----------|--------|
| State dir may not exist | Medium | Now `makedirs(..., 0o700)`. |
| Log/status permissions | Medium | Created with mode `0o600` where possible. |
| Lock file | OK | Exclusive non-blocking `fcntl` lock retained. |
| Logs/state not ignored by git | Medium | Added `.gitignore` for `sniper-state/`, logs, lock/status/attempts, `.env`. |

### Low — API robustness

| Finding | Severity | Notes |
|---------|----------|--------|
| HTTP timeouts | OK | Already 60s; configurable via `--api-timeout`. |
| Rate limits | OK | `RateLimit-Remaining` slowdown + 429 `Retry-After` retained and documented in README. |
| Rate-limit vs blind rounds | Low | Blind rounds paused when remaining &lt; `--rl-low`. |

### Git history

| Check | Result |
|-------|--------|
| Commit count | 1 (`196ba12`) |
| Secrets in blob | None (token from env only) |
| PII in blob | Yes — SSH key id, server id, hostname, workspace path (addressed by rewrite; history of the private repo still contains them until/unless history is rewritten) |

**History note:** Making the repo public will publish the initial commit as-is. That commit has **no secrets**, but it does contain the personal identifiers listed above. Options before flipping visibility:

1. **Acceptable for most:** merge this PR (tree is clean) and publish; personal ids in the old commit are low risk (not credentials) but are still scrapable from history.
2. **Stronger:** after merge, replace history with a single squashed public commit (or orphan branch) that only contains the cleaned tree, then force-push before going public. Not done automatically here.

---

## What we changed

1. **`sniper.py`** — configurable via env/CLI; removed personal constants; `create_pending` single-purchase hardening; token redaction; restrictive state file modes; dry-run and `--self-test`; optional `--max-hourly-eur` and `--no-blind`.
2. **`README.md`** — purpose, setup, dry-run, live example, cost warning, rate limits, single-purchase caveats.
3. **`LICENSE`** — MIT, Copyright (c) 2026 Tjaž Eržen.
4. **`.gitignore`** — state, logs, locks, `.env`.
5. **`test_sniper.py`** — unit/CLI tests with no token.
6. **This file** — audit record.

## Residual risks (accept before running)

- A valid token with create permission can spend real money; dry-run first.
- Hetzner name uniqueness is per **project**; wrong project token ⇒ wrong bill.
- Availability flags can lag; blind mode may 412/`resource_unavailable` often — that is expected, not a buy.
- Do not run two snipers with different names against the same intent.
