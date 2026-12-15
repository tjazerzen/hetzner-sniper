#!/usr/bin/env python3
"""Hetzner sniper: buy ONE tjaz-dev-32gb (cax41 only for 12h, then cax41 then cx53)."""
import json, os, sys, time, fcntl, datetime, urllib.request, urllib.error, urllib.parse

DIR = os.environ.get("SNIPER_DIR", "/workspace/hetzner-sniper")  # override for tests only
LOG = f"{DIR}/sniper.log"
STATUS = f"{DIR}/status.json"
STARTF = f"{DIR}/started_at"
ATTEMPTSF = f"{DIR}/attempts"
LOCK = f"{DIR}/sniper.lock"
API = "https://api.hetzner.cloud/v1"
NAME = "tjaz-dev-32gb"
TOKEN = os.environ.get("HETZNER_API_TOKEN", "")
SSH_KEYS = [117565016]
LOCATIONS = ["nbg1", "fsn1", "hel1"]
IMAGES = {"cax41": 161547270, "cx53": 161547269}  # ubuntu-24.04 arm / x86
INTERVAL = 30
PHASE2_AFTER = 12 * 3600
EXISTING_DEV = 179377772
FLAG_INTERVAL = 5          # availability-flag poll interval
FLAG_INTERVAL_SLOW = 30    # flag poll interval when rate-limit budget is low
RL_LOW = 300               # RateLimit-Remaining below this -> slow flag polls, skip blind rounds
RL_RECOVER = 400           # resume normal pace once remaining is back at/above this
DRY_RUN = os.environ.get("SNIPER_DRY_RUN") == "1"   # testing only: never POST

def now(): return time.time()
def iso(t=None):
    return datetime.datetime.fromtimestamp(t if t is not None else now()).astimezone().isoformat(timespec="seconds")
def log(msg):
    with open(LOG, "a") as f: f.write(f"{iso()} {msg}\n")

rl = {"remaining": None, "low": False}

def note_headers(hdr):
    for k, v in (hdr or {}).items():
        if k.lower() == "ratelimit-remaining":
            try: rl["remaining"] = int(v)
            except Exception: pass

def api(method, path, body=None):
    if DRY_RUN and method == "POST":
        log(f"DRY_RUN: suppressed POST {path} {json.dumps(body)}")
        return 412, {"error": {"code": "resource_unavailable", "message": "dry-run"}}, {}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            h = dict(r.headers); note_headers(h)
            return r.status, json.loads(r.read() or b"{}"), h
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: j = json.loads(raw)
        except Exception: j = {"error": {"code": f"http_{e.code}", "message": raw[:300].decode(errors="replace")}}
        h = dict(e.headers); note_headers(h)
        return e.code, j, h
    except Exception as e:
        return 0, {"error": {"code": "network_error", "message": str(e)[:300]}}, {}

state = {"state": "running", "started_at": None, "phase": "cax41_only", "attempts": 0,
         "last_attempt_at": None, "last_error": None}
def save():
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f: json.dump(state, f, indent=2)
    os.replace(tmp, STATUS)

def find_existing():
    st, j, _ = api("GET", "/servers?name=" + urllib.parse.quote(NAME))
    if st != 200: return None, st, j
    for s in j.get("servers", []):
        if s.get("name") == NAME: return s, st, j
    return None, st, j

def srv_info(s):
    pn = s.get("public_net") or {}
    return {"id": s.get("id"), "name": s.get("name"),
            "type": (s.get("server_type") or {}).get("name"),
            "location": ((s.get("location") or {}).get("name")) or ((s.get("datacenter") or {}).get("location") or {}).get("name"),
            "ipv4": (pn.get("ipv4") or {}).get("ip"),
            "ipv6": (pn.get("ipv6") or {}).get("ip"),
            "status": s.get("status")}

def mark_bought(s, why):
    if s.get("id") == EXISTING_DEV: return
    state["state"] = "bought"; state["server"] = srv_info(s)
    save(); log(f"BOUGHT ({why}): {json.dumps(state['server'])}")

def stop_error(msg):
    state["state"] = "stopped_error"; state["last_error"] = msg
    save(); log(f"STOPPED_ERROR: {msg}")
    sys.exit(2)

RETRY_CODES = {"resource_unavailable", "placement_error", "rate_limit_exceeded", "conflict",
               "locked", "timeout", "network_error", "service_error", "maintenance", "server_error"}
def retryable(status, err):
    code = (err or {}).get("code", "")
    msg = ((err or {}).get("message") or "").lower()
    if status in (0, 429, 500, 502, 503, 504, 423): return True
    if code in RETRY_CODES: return True
    if "location" in msg and "disabled" in msg: return True
    if "unavailable" in msg or "capacity" in msg or "placement" in msg: return True
    return False


class Bought(Exception): pass
class BreakRound(Exception): pass

def attempt_create(t, loc, tag, net_counter):
    """One guarded create: name check, POST, action wait. Raises Bought when done."""
    ex, st, j = find_existing()
    if ex: mark_bought(ex, "found existing by name before create"); raise Bought()
    body = {"name": NAME, "server_type": t, "location": loc, "image": IMAGES[t],
            "ssh_keys": SSH_KEYS, "labels": {"created_by": "sniper"},
            "public_net": {"enable_ipv4": True, "enable_ipv6": True},
            "start_after_create": True}
    st, j, hdr = api("POST", "/servers", body)
    state["attempts"] += 1
    state["last_attempt_at"] = iso()
    open(ATTEMPTSF, "w").write(str(state["attempts"]))
    if st in (200, 201) and j.get("server"):
        s = j["server"]
        # wait for the create action: Hetzner can accept, then fail placement and drop the server
        act = (j.get("action") or {}).get("id")
        ok = True
        if act:
            for _ in range(60):
                sta, ja, _ = api("GET", f"/actions/{act}")
                a = (ja or {}).get("action") or {}
                if a.get("status") == "success": break
                if a.get("status") == "error":
                    ok = False; break
                time.sleep(5)
        if not ok:
            msg = f"{t} {loc} -> accepted but create action failed: {a.get('error')}"
            state["last_error"] = msg; save(); log("retry: " + msg)
            return
        # refresh to get final IPs if needed
        st2, j2, _ = api("GET", f"/servers/{s['id']}")
        if st2 == 200: s = j2["server"]
        log(f"create {t} {loc} -> {st} success{tag}")
        mark_bought(s, f"created {t} in {loc}{tag}"); raise Bought()
    err = j.get("error") or {}
    msg = f"{t} {loc} -> HTTP {st} {err.get('code')}: {err.get('message')}{tag}"
    state["last_error"] = msg
    if st == 0:
        # timeout / network error: the server may have been created anyway -> name check first
        for i in range(3):
            ex, stn, jn = find_existing()
            if ex:
                mark_bought(ex, f"found existing by name after timeout/network error on POST {t} {loc}")
                raise Bought()
            if stn == 200: break
            time.sleep(3)
        log(f"name check after timeout/network error on {t} {loc}: not found")
    if err.get("code") == "uniqueness_error":
        ex, _, _ = find_existing()
        if ex: mark_bought(ex, "uniqueness_error, found by name"); raise Bought()
        save(); log(msg + " (uniqueness, not found by name; continuing)"); return
    if retryable(st, err):
        save(); log("retry: " + msg)
        if st == 429:
            ra = hdr.get("Retry-After")
            try: w = int(ra)
            except Exception: w = 60
            time.sleep(min(max(w, 5), 300))
        if st == 0:
            net_counter[0] += 1
            if net_counter[0] >= 3: raise BreakRound()
        time.sleep(1)
        return
    save(); log("fatal: " + msg)
    stop_error(msg)

def blind_round(types):
    """The original 30 s round: name check, then create attempts type x location."""
    ex, st, j = find_existing()
    if ex: mark_bought(ex, "found existing by name"); raise Bought()
    if st != 200 and not retryable(st, j.get("error")):
        stop_error(f"GET /servers {st}: {j.get('error')}")
    net_counter = [0]
    try:
        for t in types:
            for loc in LOCATIONS:
                attempt_create(t, loc, "", net_counter)
    except BreakRound:
        pass

flags_seen = {}
def pick_available(server_types, types):
    """Pure decision function: allowed (type, location) pairs whose flag is true,
    in priority order cax41 before cx53, nbg1 -> fsn1 -> hel1."""
    avail = {}
    for stype in server_types or []:
        for l in stype.get("locations") or []:
            avail[(stype.get("name"), l.get("name"))] = bool(l.get("available"))
    return [(t, loc) for t in types for loc in LOCATIONS if avail.get((t, loc)) is True], avail

def flag_poll(types):
    st, j, hdr = api("GET", "/server_types?per_page=50")
    if st != 200:
        log(f"FLAG poll failed: HTTP {st} {(j.get('error') or {}).get('code')}")
        if st in (401, 403):
            stop_error(f"GET /server_types {st}: {j.get('error')}")
        return
    pairs, avail = pick_available(j.get("server_types"), types)
    desc = " ".join(f"{t}@{loc}={'true' if avail.get((t, loc)) else 'false'}" for t in types for loc in LOCATIONS)
    log(f"FLAG poll: {desc} rl_remaining={rl['remaining']}")
    for t in types:
        for loc in LOCATIONS:
            v = bool(avail.get((t, loc)))
            if flags_seen.get((t, loc)) != v:
                if (t, loc) in flags_seen or v:
                    log(f"FLAG {t} {loc} available={'true' if v else 'false'}")
                flags_seen[(t, loc)] = v
    if not pairs: return
    net_counter = [0]
    try:
        for t, loc in pairs:
            log(f"FLAG fast path: trying {t} {loc}")
            attempt_create(t, loc, " (flag fast path)", net_counter)
    except BreakRound:
        pass

def update_rl_mode():
    rem = rl["remaining"]
    if rem is None: return
    if not rl["low"] and rem < RL_LOW:
        rl["low"] = True
        log(f"RATELIMIT low: remaining={rem} < {RL_LOW}; flag polls every {FLAG_INTERVAL_SLOW}s, blind rounds paused")
    elif rl["low"] and rem >= RL_RECOVER:
        rl["low"] = False
        log(f"RATELIMIT recovered: remaining={rem}; normal pace")

def main():
    if not TOKEN: print("no token"); sys.exit(1)
    lf = open(LOCK, "w")
    try: fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another sniper holds the lock"); sys.exit(1)
    lf.write(str(os.getpid())); lf.flush()

    if os.path.exists(STATUS):
        try:
            old = json.load(open(STATUS))
            if old.get("state") in ("bought", "stopped_error"):
                log(f"status is {old['state']}; not restarting"); print("final state", old["state"]); return
        except Exception: pass

    if os.path.exists(STARTF): started = float(open(STARTF).read().strip())
    else:
        started = now(); open(STARTF, "w").write(str(started))
    if os.path.exists(ATTEMPTSF):
        try: state["attempts"] = int(open(ATTEMPTSF).read().strip())
        except Exception: pass
    state["started_at"] = iso(started)
    state["switch_at"] = iso(started + PHASE2_AFTER)
    log(f"START pid={os.getpid()} started_at={state['started_at']} switch_to_cx53_at={state['switch_at']}")

    # startup validation (read-only)
    st, j, _ = api("GET", f"/servers/{EXISTING_DEV}")
    if st != 200: stop_error(f"validation GET server failed {st}: {j.get('error')}")
    for t, img in IMAGES.items():
        st, j, _ = api("GET", "/server_types?name=" + t)
        if st != 200 or not j.get("server_types"): stop_error(f"validation type {t} failed {st}: {j.get('error')}")
        st, j, _ = api("GET", f"/images/{img}")
        if st != 200: stop_error(f"validation image {img} failed {st}: {j.get('error')}")
    log("validation ok: types cax41/cx53 and images present")
    save()

    next_blind = now()
    next_flag = now()
    try:
      while True:
        phase2 = now() - started >= PHASE2_AFTER
        state["phase"] = "cax41_and_cx53" if phase2 else "cax41_only"
        types = ["cax41", "cx53"] if phase2 else ["cax41"]
        update_rl_mode()
        t_now = now()
        if t_now >= next_flag:
            flag_poll(types)
            next_flag = now() + (FLAG_INTERVAL_SLOW if rl["low"] else FLAG_INTERVAL)
        if t_now >= next_blind:
            if rl["low"]:
                log(f"BLIND round skipped (rate limit low, remaining={rl['remaining']})")
            else:
                log("BLIND round start")
                blind_round(types)
            next_blind += INTERVAL
            if next_blind < now(): next_blind = now() + INTERVAL
        save()
        nap = min(next_flag, next_blind) - now()
        if nap > 0: time.sleep(min(nap, 5))
    except Bought:
        return

if __name__ == "__main__":
    main()
