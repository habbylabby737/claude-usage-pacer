#!/usr/bin/env python3
"""usage-pacer: live Claude plan usage (5-hour + weekly) with a pace check.

Prints utilization, reset times and pacing advice. Never prints the OAuth token.
Stdlib only. Usage:  python3 usage.py [--json] [--fresh] [--input FILE]

Readings are cached (usage JSON only, never the token) so many callers share one request.
--fresh skips the cache. On HTTP 429 the meter backs off and serves the last cached reading.

Env (all optional):
  PACER_CAP_5H      target ceiling for the 5-hour window, percent (default 95)
  PACER_CAP_7D      target ceiling for the weekly window, percent (default 95)
  PACER_TOLERANCE   +/- band around the pace line counted as on pace (default 5)
  PACER_CACHE_TTL   seconds a cached reading stays fresh (default 90)
  PACER_LIGHT_DAYS  comma-separated weekdays (Monday=0) that are light duty: creative
                    free time instead of node churn (default empty = none; 6 = Sunday)
  PACER_LIGHT_WEIGHT share of a full day's budget a light day gets (default 0.35; 0 = full rest)
  PACER_TZ          time zone for light days (default America/Chicago)
  CLAUDE_CONFIG_DIR Claude Code config dir (default ~/.claude)
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ENDPOINT = "https://api.anthropic.com/api/oauth/usage"  # undocumented; may change
WINDOWS = [("five_hour", "5h", 5 * 3600, "PACER_CAP_5H"), ("seven_day", "7d", 7 * 86400, "PACER_CAP_7D"),
           ("seven_day_fable", "7d Fable", 7 * 86400, "PACER_CAP_7D")]


def scoped_weekly(data):
    # Model-scoped weekly limits (e.g. Fable only) arrive in data["limits"], not seven_day:
    # the app said AHEAD while the pacer, reading only the all-models bucket, said ON PACE).
    for lim in data.get("limits") or []:
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name") or ""
        if lim.get("kind") == "weekly_scoped" and model.lower() == "fable":
            data["seven_day_fable"] = {"utilization": lim.get("percent"), "resets_at": lim.get("resets_at")}
    return data
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "usage-pacer", "usage.json")
CACHE_TTL = float(os.environ.get("PACER_CACHE_TTL", 90))
# Optional light-duty days: a reduced daily budget on chosen weekdays.
# Weekday numbers, Monday=0.
LIGHT_DAYS = {int(d) for d in os.environ.get("PACER_LIGHT_DAYS", "").split(",") if d.strip()}
LIGHT_WEIGHT = float(os.environ.get("PACER_LIGHT_WEIGHT", 0.35))
PACER_TZ = ZoneInfo(os.environ.get("PACER_TZ", "America/Chicago"))


class RateLimited(Exception):
    def __init__(self, retry_after):
        Exception.__init__(self, retry_after)
        self.retry_after = retry_after


def die(msg):
    sys.stderr.write("usage-pacer: " + msg + "\n")
    sys.exit(1)


def load_cache():
    try:
        with open(CACHE) as f:
            c = json.load(f)
    except (OSError, ValueError):
        return {}
    return c if isinstance(c, dict) else {}


def save_cache(c):
    # Best effort: an unwritable cache only costs an extra request.
    tmp = "%s.%d.tmp" % (CACHE, os.getpid())
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(c, f)
        os.replace(tmp, CACHE)
    except OSError:
        pass


def read_token():
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    path = os.path.join(cfg, ".credentials.json")
    raw = None
    if os.path.isfile(path):
        with open(path) as f:
            raw = f.read()
    elif sys.platform == "darwin":
        r = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            raw = r.stdout
    if not raw:
        die("no Claude Code login found. Log in with `claude` first.")
    try:
        return json.loads(raw)["claudeAiOauth"]["accessToken"]
    except (KeyError, TypeError, ValueError):
        die("credentials found but no OAuth token. API-key logins have no plan limits to meter.")


def fetch():
    req = urllib.request.Request(ENDPOINT, headers={
        "Authorization": "Bearer " + read_token(),
        "anthropic-beta": "oauth-2025-04-20",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            die("token rejected (likely expired). Run any `claude` command to refresh it, then retry.")
        if e.code == 429:
            ra = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
            raise RateLimited(int(ra) if ra.isdigit() else 60)
        die("usage endpoint returned HTTP %d" % e.code)
    except urllib.error.URLError as e:
        die("network error: %s" % e.reason)


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def get_usage(fresh=False):
    c = load_cache()
    now = time.time()
    data, at, backoff = c.get("data"), num(c.get("fetched_at")), num(c.get("backoff_until"))
    if not isinstance(data, dict) or at is None:
        data = at = None
    age = None if at is None else now - at
    if data and not fresh and 0 <= age < CACHE_TTL:
        return data
    try:
        if backoff is not None and now < backoff:
            raise RateLimited(int(backoff - now) + 1)
        data = fetch()
    except RateLimited as e:
        if backoff is None or now >= backoff:
            c["backoff_until"] = now + e.retry_after
            save_cache(c)
        if not data:
            die("usage endpoint rate-limited (HTTP 429). Retry in %ds." % e.retry_after)
        sys.stderr.write("usage-pacer: rate-limited; using reading cached %ds ago\n" % max(age, 0))
        return data
    save_cache({"fetched_at": now, "data": data})
    return data


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fmt_left(secs):
    m = int(secs // 60)
    d, m = divmod(m, 1440)
    h, m = divmod(m, 60)
    return ("%dd %dh" % (d, h)) if d else ("%dh%02dm" % (h, m))


def is_light_day(t):
    return t.astimezone(PACER_TZ).weekday() in LIGHT_DAYS


def working_seconds(start, end):
    """Seconds in [start, end), with light-day seconds counted at LIGHT_WEIGHT, in PACER_TZ."""
    total, t = 0.0, start
    while t < end:
        local = t.astimezone(PACER_TZ)
        nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        step_end = min(nxt.astimezone(timezone.utc), end)
        weight = LIGHT_WEIGHT if local.weekday() in LIGHT_DAYS else 1.0
        total += weight * (step_end - t).total_seconds()
        t = step_end
    return total


def assess(data, now):
    data = scoped_weekly(dict(data))
    tol = float(os.environ.get("PACER_TOLERANCE", 5))
    out = {}
    for key, label, length, cap_env in WINDOWS:
        w = data.get(key) or {}
        used, reset = w.get("utilization"), w.get("resets_at")
        cap = float(os.environ.get(cap_env, 95))
        if used is None:
            out[label] = {"status": "N/A"}
            continue
        used = float(used)
        if not reset:  # no active window yet
            out[label] = {"used": used, "cap": cap, "status": "IDLE", "target": 0.0}
            continue
        left = max((parse_time(reset) - now).total_seconds(), 0.0)
        if left == 0:  # window already rolled over; these numbers are stale
            out[label] = {"used": used, "cap": cap, "status": "RESET", "target": 0.0}
            continue
        elapsed = min(max(length - left, 0.0), length)
        target = cap * elapsed / length
        if label == "7d" and LIGHT_DAYS:
            # Light days hold a reduced share of the weekly budget: the pace line climbs
            # slowly through them and the rest of the cap goes to the full days.
            end = parse_time(reset)
            start = end - timedelta(seconds=length)
            work_total = working_seconds(start, end)
            if work_total > 0:
                target = cap * working_seconds(start, min(now, end)) / work_total
        if used >= cap:
            status = "AT CAP"
        elif used > target + tol:
            status = "AHEAD"
        elif used < target - tol:
            status = "BEHIND"
        else:
            status = "ON PACE"
        room = (cap - used) / (left / 3600)
        out[label] = {"used": used, "cap": cap, "target": round(target, 1), "status": status,
                      "resets_at": reset, "left_sec": int(left), "room_pct_per_hour": round(max(room, 0.0), 2)}
    return out, advice(out, is_light_day(now) and bool(LIGHT_DAYS))


def advice(out, light=False):
    # The weekly window is the binding cap: never let the 5h window push it over.
    rank = {"AT CAP": 3, "AHEAD": 2}
    wk = max((out.get(k, {}).get("status") for k in ("7d", "7d Fable")), key=lambda x: rank.get(x, 0))
    if wk not in rank:
        wk = out.get("7d", {}).get("status")
    fh = out.get("5h", {}).get("status")
    if light and LIGHT_WEIGHT == 0:
        return "REST DAY: agents are off today. Launch nothing; only the King's own requests."
    if light and fh == "AT CAP" and wk != "AT CAP":
        return "WAIT: 5h cap reached. Resume after the 5h reset."
    if light and wk != "AT CAP":
        pace = "ahead of the light-day line, wind down" if wk == "AHEAD" else "stay at or under the light-day line"
        return ("LIGHT DUTY: creative free time. Create, innovate and ideate toward graph goals; "
                "no node churn (no build/review/merge trains). " + pace[0].upper() + pace[1:] + ".")
    if wk == "AT CAP":
        return "STOP: weekly cap reached. Only essential work until the weekly reset."
    if wk == "AHEAD":
        return "SLOW DOWN: ahead of weekly pace. Hold back even if the 5h window has room."
    if fh == "AT CAP":
        return "WAIT: 5h cap reached. Resume after the 5h reset."
    if fh == "AHEAD":
        return "EASE OFF: ahead of 5h pace. Pause or stagger one parallel task."
    if "RESET" in (wk, fh):
        return "RECHECK: a window just reset. Run the meter again for fresh numbers."
    if fh in ("BEHIND", "IDLE"):
        return "SPEED UP: capacity is going unused. Add one parallel task or do more yourself."
    return "HOLD: on pace. Keep the current workload."


def main(argv):
    as_json = "--json" in argv
    if "--input" in argv:
        i = argv.index("--input")
        if i + 1 >= len(argv):
            die("--input needs a file path")
        with open(argv[i + 1]) as f:
            data = json.load(f)
    else:
        data = get_usage(fresh="--fresh" in argv)
    now = datetime.now(timezone.utc)
    out, adv = assess(data, now)
    if as_json:
        print(json.dumps({"windows": out, "advice": adv}))
        return
    for label in ("5h", "7d"):
        w = out.get(label, {})
        if w.get("status") in (None, "N/A"):
            print("%s  n/a" % label)
            continue
        line = "%s  used %3.0f%%  target %3.0f%%  %s" % (label, w["used"], w.get("target", 0), w["status"])
        if "left_sec" in w:
            local = parse_time(w["resets_at"]).astimezone()
            when = local.strftime("%a %I:%M %p").replace(" 0", " ")
            line = "%-38s resets in %s (%s)  room %.1f%%/h" % (line, fmt_left(w["left_sec"]), when, w["room_pct_per_hour"])
        print(line)
    print("advice: " + adv)


if __name__ == "__main__":
    main(sys.argv[1:])
