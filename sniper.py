#!/usr/bin/env python3
"""Hetzner Cloud server sniper: poll availability and buy exactly one server.

stdlib only. API token must come from HETZNER_API_TOKEN (never logged).
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.hetzner.cloud/v1"
DEFAULT_LOCATIONS = ["nbg1", "fsn1", "hel1"]
DEFAULT_IMAGE = "ubuntu-24.04"
DEFAULT_DIR = os.path.join(".", "sniper-state")
HOSTNAME_RE = re.compile(r"^(?=.{1,63}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)*$")

RETRY_CODES = {
    "resource_unavailable",
    "placement_error",
    "rate_limit_exceeded",
    "conflict",
    "locked",
    "timeout",
    "network_error",
    "service_error",
    "maintenance",
    "server_error",
}


class Bought(Exception):
    """Server purchased or found; stop the loop."""


class BreakRound(Exception):
    """Too many network errors in one round; back off."""


class Config:
    def __init__(
        self,
        *,
        token: str,
        name: str,
        server_types: list[str],
        phase2_types: list[str],
        phase2_after: float,
        locations: list[str],
        image: str,
        ssh_keys: list[str | int],
        interval: float,
        flag_interval: float,
        flag_interval_slow: float,
        rl_low: int,
        rl_recover: int,
        max_hourly_eur: float | None,
        dry_run: bool,
        blind: bool,
        state_dir: str,
        api_timeout: float,
    ) -> None:
        self.token = token
        self.name = name
        self.server_types = server_types
        self.phase2_types = phase2_types
        self.phase2_after = phase2_after
        self.locations = locations
        self.image = image
        self.ssh_keys = ssh_keys
        self.interval = interval
        self.flag_interval = flag_interval
        self.flag_interval_slow = flag_interval_slow
        self.rl_low = rl_low
        self.rl_recover = rl_recover
        self.max_hourly_eur = max_hourly_eur
        self.dry_run = dry_run
        self.blind = blind
        self.state_dir = state_dir
        self.api_timeout = api_timeout

    @property
    def log_path(self) -> str:
        return os.path.join(self.state_dir, "sniper.log")

    @property
    def status_path(self) -> str:
        return os.path.join(self.state_dir, "status.json")

    @property
    def started_path(self) -> str:
        return os.path.join(self.state_dir, "started_at")

    @property
    def attempts_path(self) -> str:
        return os.path.join(self.state_dir, "attempts")

    @property
    def lock_path(self) -> str:
        return os.path.join(self.state_dir, "sniper.lock")


def now() -> float:
    return time.time()


def iso(t: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(t if t is not None else now()).astimezone().isoformat(timespec="seconds")


def split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


def parse_ssh_key(raw: str) -> str | int:
    raw = raw.strip()
    if not raw:
        raise ValueError("empty SSH key")
    if raw.isdigit():
        return int(raw)
    return raw


def redact(text: str, token: str) -> str:
    """Remove API token from strings that might land in logs or errors."""
    if not text:
        return text
    out = str(text)
    if token:
        out = out.replace(token, "[REDACTED]")
        if len(token) > 8:
            out = out.replace(token[:8], "[REDACTED]")
    out = re.sub(r"(?i)(Bearer\s+)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(Authorization['\"]?\s*[:=]\s*['\"]?Bearer\s+)\S+", r"\1[REDACTED]", out)
    return out


def validate_hostname(name: str) -> None:
    if not HOSTNAME_RE.match(name):
        raise SystemExit(
            f"invalid server name {name!r}: must be a hostname (letters, digits, dots, hyphens; "
            "no underscores or spaces)"
        )


def pick_available(
    server_types_payload: list[dict[str, Any]] | None,
    types: list[str],
    locations: list[str],
) -> tuple[list[tuple[str, str]], dict[tuple[str, str], bool]]:
    """Return available (type, location) pairs in priority order, plus the full flag map."""
    avail: dict[tuple[str, str], bool] = {}
    for stype in server_types_payload or []:
        for loc in stype.get("locations") or []:
            avail[(stype.get("name"), loc.get("name"))] = bool(loc.get("available"))
    pairs = [(t, loc) for t in types for loc in locations if avail.get((t, loc)) is True]
    return pairs, avail


def hourly_price_eur(server_type: dict[str, Any], location: str) -> float | None:
    """Best-effort net hourly price for type@location from GET /server_types payload."""
    for price in server_type.get("prices") or []:
        if price.get("location") == location:
            hourly = (price.get("price_hourly") or {}).get("net")
            if hourly is None:
                return None
            try:
                return float(hourly)
            except (TypeError, ValueError):
                return None
    return None


def filter_by_max_price(
    pairs: list[tuple[str, str]],
    server_types_payload: list[dict[str, Any]] | None,
    max_hourly_eur: float | None,
) -> list[tuple[str, str]]:
    if max_hourly_eur is None:
        return pairs
    by_name = {s.get("name"): s for s in (server_types_payload or [])}
    kept: list[tuple[str, str]] = []
    for t, loc in pairs:
        price = hourly_price_eur(by_name.get(t) or {}, loc)
        if price is None or price <= max_hourly_eur:
            kept.append((t, loc))
    return kept


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Poll Hetzner Cloud availability and create exactly one server when stock returns.",
        epilog="API token is read only from HETZNER_API_TOKEN (never pass it on the CLI).",
    )
    p.add_argument("--name", default=os.environ.get("SNIPER_NAME", ""), help="Unique server hostname to create")
    p.add_argument(
        "--server-types",
        default=os.environ.get("SNIPER_SERVER_TYPES", "cax41"),
        help="Comma-separated types in priority order (default: cax41)",
    )
    p.add_argument(
        "--phase2-types",
        default=os.environ.get("SNIPER_PHASE2_TYPES", ""),
        help="Optional extra types (comma-separated) tried after --phase2-after seconds",
    )
    p.add_argument(
        "--phase2-after",
        type=float,
        default=float(os.environ.get("SNIPER_PHASE2_AFTER", str(12 * 3600))),
        help="Seconds before phase-2 types are included (default: 43200 = 12h)",
    )
    p.add_argument(
        "--locations",
        default=os.environ.get("SNIPER_LOCATIONS", ",".join(DEFAULT_LOCATIONS)),
        help="Comma-separated locations in priority order",
    )
    p.add_argument(
        "--image",
        default=os.environ.get("SNIPER_IMAGE", DEFAULT_IMAGE),
        help="Image name or id (default: ubuntu-24.04)",
    )
    p.add_argument(
        "--ssh-key",
        action="append",
        default=None,
        help="SSH key name or id (repeatable). Or set SNIPER_SSH_KEYS=name1,123",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=float(os.environ.get("SNIPER_INTERVAL", "30")),
        help="Blind-round interval seconds (default: 30)",
    )
    p.add_argument(
        "--flag-interval",
        type=float,
        default=float(os.environ.get("SNIPER_FLAG_INTERVAL", "5")),
        help="Availability flag poll interval seconds (default: 5)",
    )
    p.add_argument(
        "--flag-interval-slow",
        type=float,
        default=float(os.environ.get("SNIPER_FLAG_INTERVAL_SLOW", "30")),
        help="Flag poll interval when rate-limit budget is low (default: 30)",
    )
    p.add_argument(
        "--rl-low",
        type=int,
        default=int(os.environ.get("SNIPER_RL_LOW", "300")),
        help="RateLimit-Remaining below this slows polls and pauses blind rounds",
    )
    p.add_argument(
        "--rl-recover",
        type=int,
        default=int(os.environ.get("SNIPER_RL_RECOVER", "400")),
        help="Resume normal pace once RateLimit-Remaining is at/above this",
    )
    p.add_argument(
        "--max-hourly-eur",
        type=float,
        default=(float(os.environ["SNIPER_MAX_HOURLY_EUR"]) if os.environ.get("SNIPER_MAX_HOURLY_EUR") else None),
        help="Skip type/location pairs whose net hourly price exceeds this (EUR)",
    )
    p.add_argument(
        "--dir",
        default=os.environ.get("SNIPER_DIR", DEFAULT_DIR),
        help=f"State/log directory (default: {DEFAULT_DIR})",
    )
    p.add_argument(
        "--api-timeout",
        type=float,
        default=float(os.environ.get("SNIPER_API_TIMEOUT", "60")),
        help="HTTP timeout seconds (default: 60)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("SNIPER_DRY_RUN") == "1",
        help="Never POST /servers; log what would be created",
    )
    p.add_argument(
        "--no-blind",
        action="store_true",
        help="Disable blind create rounds; only create when availability flags flip true",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in checks (no API token required) and exit",
    )
    return p


def load_config(argv: list[str] | None = None) -> Config:
    args = build_arg_parser().parse_args(argv)
    if args.self_test:
        # Handled in main before token/config are required.
        return Config(
            token="",
            name="self-test",
            server_types=["cax41"],
            phase2_types=[],
            phase2_after=0,
            locations=list(DEFAULT_LOCATIONS),
            image=DEFAULT_IMAGE,
            ssh_keys=[],
            interval=30,
            flag_interval=5,
            flag_interval_slow=30,
            rl_low=300,
            rl_recover=400,
            max_hourly_eur=None,
            dry_run=True,
            blind=True,
            state_dir=DEFAULT_DIR,
            api_timeout=60,
        )

    token = os.environ.get("HETZNER_API_TOKEN", "").strip()
    if not token and not args.dry_run:
        raise SystemExit("HETZNER_API_TOKEN is required (set in the environment; do not pass on the CLI)")

    name = args.name.strip()
    if not name:
        raise SystemExit("--name / SNIPER_NAME is required")
    validate_hostname(name)

    server_types = split_csv(args.server_types)
    if not server_types:
        raise SystemExit("--server-types must list at least one type")
    phase2_types = split_csv(args.phase2_types)
    locations = split_csv(args.locations)
    if not locations:
        raise SystemExit("--locations must list at least one location")

    ssh_raw: list[str] = []
    if args.ssh_key:
        ssh_raw.extend(args.ssh_key)
    ssh_raw.extend(split_csv(os.environ.get("SNIPER_SSH_KEYS", "")))
    if not ssh_raw:
        raise SystemExit("at least one --ssh-key or SNIPER_SSH_KEYS is required")
    try:
        ssh_keys = [parse_ssh_key(x) for x in ssh_raw]
    except ValueError as e:
        raise SystemExit(str(e)) from e

    if args.rl_recover < args.rl_low:
        raise SystemExit("--rl-recover must be >= --rl-low")

    return Config(
        token=token,
        name=name,
        server_types=server_types,
        phase2_types=phase2_types,
        phase2_after=max(0.0, args.phase2_after),
        locations=locations,
        image=args.image.strip(),
        ssh_keys=ssh_keys,
        interval=max(1.0, args.interval),
        flag_interval=max(1.0, args.flag_interval),
        flag_interval_slow=max(1.0, args.flag_interval_slow),
        rl_low=args.rl_low,
        rl_recover=args.rl_recover,
        max_hourly_eur=args.max_hourly_eur,
        dry_run=bool(args.dry_run),
        blind=not args.no_blind,
        state_dir=os.path.abspath(args.dir),
        api_timeout=max(1.0, args.api_timeout),
    )


def ensure_state_dir(cfg: Config) -> None:
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(cfg.state_dir, 0o700)
    except OSError:
        pass


def open_private(path: str, mode: str = "a"):
    flags = os.O_CREAT | os.O_RDWR
    if "a" in mode:
        flags |= os.O_APPEND
    if "w" in mode and "a" not in mode:
        flags |= os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, mode)


class Sniper:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.rl = {"remaining": None, "low": False}
        self.flags_seen: dict[tuple[str, str], bool] = {}
        self.state: dict[str, Any] = {
            "state": "running",
            "started_at": None,
            "phase": "primary",
            "attempts": 0,
            "last_attempt_at": None,
            "last_error": None,
            "dry_run": cfg.dry_run,
            "server_name": cfg.name,
            "server_types": cfg.server_types,
            "phase2_types": cfg.phase2_types,
            "locations": cfg.locations,
        }
        self._lock_fh = None

    def log(self, msg: str) -> None:
        line = f"{iso()} {redact(msg, self.cfg.token)}\n"
        with open_private(self.cfg.log_path, "a") as f:
            f.write(line)

    def save(self) -> None:
        tmp = self.cfg.status_path + ".tmp"
        with open_private(tmp, "w") as f:
            json.dump(self.state, f, indent=2)
            f.write("\n")
        os.replace(tmp, self.cfg.status_path)
        try:
            os.chmod(self.cfg.status_path, 0o600)
        except OSError:
            pass

    def note_headers(self, hdr: dict[str, str] | None) -> None:
        for k, v in (hdr or {}).items():
            if k.lower() == "ratelimit-remaining":
                try:
                    self.rl["remaining"] = int(v)
                except Exception:
                    pass

    def api(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], dict[str, str]]:
        if self.cfg.dry_run and method == "POST":
            self.log(f"DRY_RUN: suppressed POST {path} {json.dumps(body)}")
            return 412, {"error": {"code": "resource_unavailable", "message": "dry-run"}}, {}

        data = json.dumps(body).encode() if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Content-Type": "application/json",
            "User-Agent": "hetzner-sniper/1.0 (+stdlib)",
        }
        req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.api_timeout) as r:
                h = dict(r.headers)
                self.note_headers(h)
                raw = r.read() or b"{}"
                return r.status, json.loads(raw), h
        except urllib.error.HTTPError as e:
            raw = e.read() or b""
            try:
                j = json.loads(raw)
            except Exception:
                msg = redact(raw[:300].decode(errors="replace"), self.cfg.token)
                j = {"error": {"code": f"http_{e.code}", "message": msg}}
            h = dict(e.headers or {})
            self.note_headers(h)
            return e.code, j, h
        except Exception as e:
            msg = redact(str(e)[:300], self.cfg.token)
            return 0, {"error": {"code": "network_error", "message": msg}}, {}

    def find_existing(self) -> tuple[dict[str, Any] | None, int, dict[str, Any]]:
        st, j, _ = self.api("GET", "/servers?name=" + urllib.parse.quote(self.cfg.name))
        if st != 200:
            return None, st, j
        for s in j.get("servers") or []:
            if s.get("name") == self.cfg.name:
                return s, st, j
        return None, st, j

    @staticmethod
    def srv_info(s: dict[str, Any]) -> dict[str, Any]:
        pn = s.get("public_net") or {}
        loc = s.get("location") or {}
        dc = s.get("datacenter") or {}
        return {
            "id": s.get("id"),
            "name": s.get("name"),
            "type": (s.get("server_type") or {}).get("name"),
            "location": loc.get("name") or ((dc.get("location") or {}).get("name")),
            "ipv4": (pn.get("ipv4") or {}).get("ip"),
            "ipv6": (pn.get("ipv6") or {}).get("ip"),
            "status": s.get("status"),
        }

    def mark_bought(self, s: dict[str, Any], why: str) -> None:
        self.state["state"] = "bought"
        self.state["server"] = self.srv_info(s)
        self.state.pop("create_pending", None)
        self.save()
        self.log(f"BOUGHT ({why}): {json.dumps(self.state['server'])}")

    def stop_error(self, msg: str) -> None:
        safe = redact(msg, self.cfg.token)
        self.state["state"] = "stopped_error"
        self.state["last_error"] = safe
        self.save()
        self.log(f"STOPPED_ERROR: {safe}")
        raise SystemExit(2)

    def retryable(self, status: int, err: dict[str, Any] | None) -> bool:
        code = (err or {}).get("code", "")
        msg = ((err or {}).get("message") or "").lower()
        if status in (0, 429, 500, 502, 503, 504, 423):
            return True
        if code in RETRY_CODES:
            return True
        if "location" in msg and "disabled" in msg:
            return True
        if "unavailable" in msg or "capacity" in msg or "placement" in msg:
            return True
        return False

    def active_types(self, started: float) -> list[str]:
        types = list(self.cfg.server_types)
        if self.cfg.phase2_types and (now() - started) >= self.cfg.phase2_after:
            for t in self.cfg.phase2_types:
                if t not in types:
                    types.append(t)
            self.state["phase"] = "primary_and_phase2"
        else:
            self.state["phase"] = "primary"
        return types

    def attempt_create(self, t: str, loc: str, tag: str, net_counter: list[int]) -> None:
        """One guarded create. Raises Bought on success / existing server."""
        if self.state.get("state") == "bought":
            raise Bought()
        if self.state.get("create_pending"):
            # Ambiguous prior POST: resolve by name before any new create.
            ex, st, j = self.find_existing()
            if ex:
                self.mark_bought(ex, "resolved create_pending by name")
                raise Bought()
            if st == 200:
                self.log("create_pending cleared: no server with configured name")
                self.state.pop("create_pending", None)
                self.save()
            else:
                self.log(f"create_pending: name check failed HTTP {st}; not creating again yet")
                raise BreakRound()

        ex, st, j = self.find_existing()
        if ex:
            self.mark_bought(ex, "found existing by name before create")
            raise Bought()

        body = {
            "name": self.cfg.name,
            "server_type": t,
            "location": loc,
            "image": self.cfg.image,
            "ssh_keys": self.cfg.ssh_keys,
            "labels": {"created_by": "hetzner-sniper"},
            "public_net": {"enable_ipv4": True, "enable_ipv6": True},
            "start_after_create": True,
        }

        # Persist intent before POST so a crash mid-flight cannot trigger a second buy
        # without a name check on the next start.
        self.state["create_pending"] = {"type": t, "location": loc, "at": iso()}
        self.save()

        st, j, hdr = self.api("POST", "/servers", body)
        self.state["attempts"] += 1
        self.state["last_attempt_at"] = iso()
        with open_private(self.cfg.attempts_path, "w") as f:
            f.write(str(self.state["attempts"]))

        if st in (200, 201) and j.get("server"):
            s = j["server"]
            act = (j.get("action") or {}).get("id")
            ok = True
            action_err: Any = None
            if act:
                for _ in range(60):
                    _sta, ja, _ = self.api("GET", f"/actions/{act}")
                    a = (ja or {}).get("action") or {}
                    if a.get("status") == "success":
                        break
                    if a.get("status") == "error":
                        ok = False
                        action_err = a.get("error")
                        break
                    time.sleep(5)
            if not ok:
                msg = f"{t} {loc} -> accepted but create action failed: {action_err}"
                self.state["last_error"] = redact(str(msg), self.cfg.token)
                self.state.pop("create_pending", None)
                self.save()
                self.log("retry: " + self.state["last_error"])
                # Server may still exist briefly; check before continuing.
                ex2, _, _ = self.find_existing()
                if ex2:
                    self.mark_bought(ex2, "found by name after failed create action")
                    raise Bought()
                return

            st2, j2, _ = self.api("GET", f"/servers/{s['id']}")
            if st2 == 200 and j2.get("server"):
                s = j2["server"]
            self.log(f"create {t} {loc} -> {st} success{tag}")
            self.mark_bought(s, f"created {t} in {loc}{tag}")
            raise Bought()

        err = j.get("error") or {}
        msg = f"{t} {loc} -> HTTP {st} {err.get('code')}: {err.get('message')}{tag}"
        self.state["last_error"] = redact(msg, self.cfg.token)

        if st == 0:
            # Timeout / network: POST may have succeeded. Never retry create until name check.
            stn = None
            for _ in range(5):
                ex, stn, _jn = self.find_existing()
                if ex:
                    self.mark_bought(ex, f"found existing by name after timeout/network error on POST {t} {loc}")
                    raise Bought()
                if stn == 200:
                    break
                time.sleep(3)
            self.log(f"name check after timeout/network error on {t} {loc}: not found")
            # Clear pending only after a clean 200 "name free" response.
            if stn == 200:
                self.state.pop("create_pending", None)

        if err.get("code") == "uniqueness_error":
            ex, _, _ = self.find_existing()
            if ex:
                self.mark_bought(ex, "uniqueness_error, found by name")
                raise Bought()
            self.state.pop("create_pending", None)
            self.save()
            self.log(self.state["last_error"] + " (uniqueness, not found by name; continuing)")
            return

        if self.retryable(st, err):
            if st != 0:
                self.state.pop("create_pending", None)
            self.save()
            self.log("retry: " + self.state["last_error"])
            if st == 429:
                ra = hdr.get("Retry-After") or hdr.get("retry-after")
                try:
                    w = int(ra)  # type: ignore[arg-type]
                except Exception:
                    w = 60
                time.sleep(min(max(w, 5), 300))
            if st == 0:
                net_counter[0] += 1
                if net_counter[0] >= 3:
                    raise BreakRound()
            time.sleep(1)
            return

        self.state.pop("create_pending", None)
        self.save()
        self.log("fatal: " + self.state["last_error"])
        self.stop_error(self.state["last_error"])

    def blind_round(self, types: list[str]) -> None:
        ex, st, j = self.find_existing()
        if ex:
            self.mark_bought(ex, "found existing by name")
            raise Bought()
        if st != 200 and not self.retryable(st, j.get("error")):
            self.stop_error(f"GET /servers {st}: {j.get('error')}")
        net_counter = [0]
        try:
            for t in types:
                for loc in self.cfg.locations:
                    self.attempt_create(t, loc, "", net_counter)
        except BreakRound:
            pass

    def flag_poll(self, types: list[str]) -> None:
        st, j, _hdr = self.api("GET", "/server_types?per_page=50")
        if st != 200:
            self.log(f"FLAG poll failed: HTTP {st} {(j.get('error') or {}).get('code')}")
            if st in (401, 403):
                self.stop_error(f"GET /server_types {st}: {j.get('error')}")
            return
        payload = j.get("server_types")
        pairs, avail = pick_available(payload, types, self.cfg.locations)
        pairs = filter_by_max_price(pairs, payload, self.cfg.max_hourly_eur)
        desc = " ".join(
            f"{t}@{loc}={'true' if avail.get((t, loc)) else 'false'}"
            for t in types
            for loc in self.cfg.locations
        )
        self.log(f"FLAG poll: {desc} rl_remaining={self.rl['remaining']}")
        for t in types:
            for loc in self.cfg.locations:
                v = bool(avail.get((t, loc)))
                if self.flags_seen.get((t, loc)) != v:
                    if (t, loc) in self.flags_seen or v:
                        self.log(f"FLAG {t} {loc} available={'true' if v else 'false'}")
                    self.flags_seen[(t, loc)] = v
        if not pairs:
            return
        net_counter = [0]
        try:
            for t, loc in pairs:
                self.log(f"FLAG fast path: trying {t} {loc}")
                self.attempt_create(t, loc, " (flag fast path)", net_counter)
        except BreakRound:
            pass

    def update_rl_mode(self) -> None:
        rem = self.rl["remaining"]
        if rem is None:
            return
        if not self.rl["low"] and rem < self.cfg.rl_low:
            self.rl["low"] = True
            self.log(
                f"RATELIMIT low: remaining={rem} < {self.cfg.rl_low}; "
                f"flag polls every {self.cfg.flag_interval_slow}s, blind rounds paused"
            )
        elif self.rl["low"] and rem >= self.cfg.rl_recover:
            self.rl["low"] = False
            self.log(f"RATELIMIT recovered: remaining={rem}; normal pace")

    def acquire_lock(self) -> None:
        self._lock_fh = open_private(self.cfg.lock_path, "w")
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another sniper holds the lock") from None
        self._lock_fh.seek(0)
        self._lock_fh.truncate()
        self._lock_fh.write(str(os.getpid()))
        self._lock_fh.flush()

    def validate_startup(self) -> None:
        if self.cfg.dry_run and not self.cfg.token:
            self.log("DRY_RUN without token: skipping live API validation")
            return

        # Resolve configured types exist; optionally enforce max price against listed prices.
        st, j, _ = self.api("GET", "/server_types?per_page=50")
        if st != 200:
            self.stop_error(f"validation GET /server_types failed {st}: {j.get('error')}")
        by_name = {s.get("name"): s for s in (j.get("server_types") or [])}
        wanted = list(dict.fromkeys(self.cfg.server_types + self.cfg.phase2_types))
        for t in wanted:
            if t not in by_name:
                self.stop_error(f"validation: unknown server type {t!r}")
            if self.cfg.max_hourly_eur is not None:
                prices = []
                for loc in self.cfg.locations:
                    p = hourly_price_eur(by_name[t], loc)
                    if p is not None:
                        prices.append(p)
                if prices and min(prices) > self.cfg.max_hourly_eur:
                    self.stop_error(
                        f"validation: {t} min hourly net {min(prices)} EUR exceeds "
                        f"--max-hourly-eur {self.cfg.max_hourly_eur}"
                    )

        # Image by name or id
        img = self.cfg.image
        if str(img).isdigit():
            st, j, _ = self.api("GET", f"/images/{img}")
        else:
            st, j, _ = self.api("GET", "/images?name=" + urllib.parse.quote(str(img)) + "&type=system")
        if st != 200 or (str(img).isdigit() and not j.get("image")) or (
            not str(img).isdigit() and not (j.get("images") or j.get("image"))
        ):
            # name filter may return images list; also try without type filter
            if not str(img).isdigit():
                st2, j2, _ = self.api("GET", "/images?name=" + urllib.parse.quote(str(img)))
                if st2 == 200 and (j2.get("images") or j2.get("image")):
                    pass
                else:
                    self.stop_error(f"validation image {img!r} failed {st}: {j.get('error')}")
            else:
                self.stop_error(f"validation image {img!r} failed {st}: {j.get('error')}")

        # SSH keys
        for key in self.cfg.ssh_keys:
            if isinstance(key, int) or str(key).isdigit():
                st, j, _ = self.api("GET", f"/ssh_keys/{int(key)}")
                if st != 200:
                    self.stop_error(f"validation SSH key id {key} failed {st}: {j.get('error')}")
            else:
                st, j, _ = self.api("GET", "/ssh_keys?name=" + urllib.parse.quote(str(key)))
                keys = j.get("ssh_keys") or []
                if st != 200 or not any(k.get("name") == key for k in keys):
                    self.stop_error(f"validation SSH key name {key!r} failed {st}: {j.get('error')}")

        # Do not create if the target name already exists
        ex, st, j = self.find_existing()
        if ex:
            self.mark_bought(ex, "already exists at startup")
            raise Bought()
        if st != 200 and not self.retryable(st, j.get("error")):
            self.stop_error(f"validation GET /servers failed {st}: {j.get('error')}")

        self.log(
            "validation ok: types="
            + ",".join(wanted)
            + f" image={self.cfg.image} ssh_keys={len(self.cfg.ssh_keys)}"
        )

    def run(self) -> int:
        ensure_state_dir(self.cfg)
        self.acquire_lock()

        if os.path.exists(self.cfg.status_path):
            try:
                with open(self.cfg.status_path) as f:
                    old = json.load(f)
                if old.get("state") == "bought":
                    self.log("status is bought; not restarting")
                    print("final state bought")
                    return 0
                if old.get("state") == "stopped_error":
                    self.log("status is stopped_error; not restarting (delete status.json to reset)")
                    print("final state stopped_error")
                    return 2
                if old.get("create_pending"):
                    self.state["create_pending"] = old["create_pending"]
                if isinstance(old.get("attempts"), int):
                    self.state["attempts"] = old["attempts"]
            except Exception:
                pass

        if os.path.exists(self.cfg.started_path):
            started = float(open(self.cfg.started_path).read().strip())
        else:
            started = now()
            with open_private(self.cfg.started_path, "w") as f:
                f.write(str(started))
        if os.path.exists(self.cfg.attempts_path):
            try:
                self.state["attempts"] = int(open(self.cfg.attempts_path).read().strip())
            except Exception:
                pass

        self.state["started_at"] = iso(started)
        if self.cfg.phase2_types:
            self.state["switch_at"] = iso(started + self.cfg.phase2_after)
        self.log(
            f"START pid={os.getpid()} dry_run={self.cfg.dry_run} name={self.cfg.name} "
            f"types={','.join(self.cfg.server_types)} phase2={','.join(self.cfg.phase2_types) or '-'} "
            f"locations={','.join(self.cfg.locations)} started_at={self.state['started_at']}"
        )

        try:
            self.validate_startup()
        except Bought:
            return 0
        self.save()

        # If we restarted with create_pending, resolve before any new POST.
        if self.state.get("create_pending"):
            ex, st, _j = self.find_existing()
            if ex:
                self.mark_bought(ex, "resolved create_pending on restart")
                return 0
            if st == 200:
                self.log("create_pending on restart: name free; clearing pending")
                self.state.pop("create_pending", None)
                self.save()
            else:
                self.stop_error(f"could not resolve create_pending (GET /servers HTTP {st})")

        next_blind = now()
        next_flag = now()
        try:
            while True:
                types = self.active_types(started)
                self.update_rl_mode()
                t_now = now()
                if t_now >= next_flag:
                    self.flag_poll(types)
                    next_flag = now() + (
                        self.cfg.flag_interval_slow if self.rl["low"] else self.cfg.flag_interval
                    )
                if t_now >= next_blind:
                    if not self.cfg.blind:
                        pass
                    elif self.rl["low"]:
                        self.log(f"BLIND round skipped (rate limit low, remaining={self.rl['remaining']})")
                    else:
                        self.log("BLIND round start")
                        # Blind rounds ignore availability flags but still respect max price when known.
                        if self.cfg.max_hourly_eur is not None:
                            st, j, _ = self.api("GET", "/server_types?per_page=50")
                            if st == 200:
                                payload = j.get("server_types")
                                allowed = filter_by_max_price(
                                    [(t, loc) for t in types for loc in self.cfg.locations],
                                    payload,
                                    self.cfg.max_hourly_eur,
                                )
                                net_counter = [0]
                                try:
                                    for t, loc in allowed:
                                        self.attempt_create(t, loc, "", net_counter)
                                except BreakRound:
                                    pass
                            else:
                                self.blind_round(types)
                        else:
                            self.blind_round(types)
                    next_blind += self.cfg.interval
                    if next_blind < now():
                        next_blind = now() + self.cfg.interval
                self.save()
                nap = min(next_flag, next_blind) - now()
                if nap > 0:
                    time.sleep(min(nap, 5))
        except Bought:
            return 0


def run_self_tests() -> int:
    """Pure checks that need no network and no token."""
    failures = 0

    def check(cond: bool, label: str) -> None:
        nonlocal failures
        if cond:
            print(f"ok  {label}")
        else:
            print(f"FAIL {label}")
            failures += 1

    pairs, avail = pick_available(
        [
            {
                "name": "cax41",
                "locations": [
                    {"name": "nbg1", "available": False},
                    {"name": "fsn1", "available": True},
                    {"name": "hel1", "available": True},
                ],
            },
            {
                "name": "cx53",
                "locations": [
                    {"name": "nbg1", "available": True},
                    {"name": "fsn1", "available": False},
                ],
            },
        ],
        ["cax41", "cx53"],
        ["nbg1", "fsn1", "hel1"],
    )
    check(pairs == [("cax41", "fsn1"), ("cax41", "hel1"), ("cx53", "nbg1")], "pick_available priority order")
    check(avail[("cax41", "nbg1")] is False, "pick_available false flag")

    payload = [
        {
            "name": "cax41",
            "prices": [
                {"location": "fsn1", "price_hourly": {"net": "0.0300"}},
                {"location": "hel1", "price_hourly": {"net": "0.0900"}},
            ],
        }
    ]
    kept = filter_by_max_price([("cax41", "fsn1"), ("cax41", "hel1")], payload, 0.05)
    check(kept == [("cax41", "fsn1")], "max hourly price filter")

    token = "super-secret-token-value"
    check("[REDACTED]" in redact(f"Bearer {token}", token), "redact bearer token")
    check(token not in redact(f"error Authorization: Bearer {token} boom", token), "redact auth header text")
    check(parse_ssh_key("12345") == 12345, "ssh key numeric id")
    check(parse_ssh_key("laptop") == "laptop", "ssh key name")

    try:
        validate_hostname("bad_name")
        check(False, "reject invalid hostname")
    except SystemExit:
        check(True, "reject invalid hostname")
    try:
        validate_hostname("ok-name.example")
        check(True, "accept valid hostname")
    except SystemExit:
        check(False, "accept valid hostname")

    # Config: dry-run without token should be loadable when name + ssh key given
    cfg = load_config(
        [
            "--dry-run",
            "--name",
            "sniper-test",
            "--ssh-key",
            "my-key",
            "--server-types",
            "cax41",
            "--dir",
            "/tmp/sniper-self-test-state",
        ]
    )
    check(cfg.dry_run is True, "dry-run config")
    check(cfg.token == "", "dry-run allows empty token")
    check(cfg.name == "sniper-test", "config name")

    check(hasattr(build_arg_parser(), "parse_args"), "argparse parser builds")

    print("self-test failures:", failures)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-test" in argv:
        return run_self_tests()
    cfg = load_config(argv)
    if cfg.dry_run and not cfg.token:
        print(
            "dry-run without HETZNER_API_TOKEN: config accepted. "
            "Set the token to exercise live GETs; POSTs stay suppressed with --dry-run.",
            file=sys.stderr,
        )
        # Still allow a local lock/state dry path without API.
        ensure_state_dir(cfg)
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "name": cfg.name,
                    "server_types": cfg.server_types,
                    "phase2_types": cfg.phase2_types,
                    "locations": cfg.locations,
                    "image": cfg.image,
                    "ssh_keys": cfg.ssh_keys,
                    "state_dir": cfg.state_dir,
                    "blind": cfg.blind,
                    "max_hourly_eur": cfg.max_hourly_eur,
                },
                indent=2,
            )
        )
        return 0
    return Sniper(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
