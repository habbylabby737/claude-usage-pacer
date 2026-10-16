#!/usr/bin/env python3
"""usage-pacer: live Claude plan usage (5-hour + weekly) with a pace check.

Prints utilization, reset times and pacing advice. Never prints the OAuth token.
Stdlib only. Usage:  python3 usage.py [--json] [--input FILE]

Env (all optional):
  PACER_CAP_5H      target ceiling for the 5-hour window, percent (default 90)
  PACER_CAP_7D      target ceiling for the weekly window, percent (default 90)
  PACER_TOLERANCE   +/- band around the pace line counted as on pace (default 5)
  CLAUDE_CONFIG_DIR Claude Code config dir (default ~/.claude)
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

ENDPOINT = "https://api.anthropic.com/api/oauth/usage"  # undocumented; may change
WINDOWS = [("five_hour", "5h", 5 * 3600, "PACER_CAP_5H"), ("seven_day", "7d", 7 * 86400, "PACER_CAP_7D")]


def die(msg):
    sys.stderr.write("usage-pacer: " + msg + "\n")
    sys.exit(1)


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
        die("usage endpoint returned HTTP %d" % e.code)
    except urllib.error.URLError as e:
        die("network error: %s" % e.reason)


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fmt_left(secs):
    m = int(secs // 60)
    d, m = divmod(m, 1440)
    h, m = divmod(m, 60)
    return ("%dd %dh" % (d, h)) if d else ("%dh%02dm" % (h, m))


def assess(data, now):
    tol = float(os.environ.get("PACER_TOLERANCE", 5))
    out = {}
    for key, label, length, cap_env in WINDOWS:
        w = data.get(key) or {}
        used, reset = w.get("utilization"), w.get("resets_at")
        cap = float(os.environ.get(cap_env, 90))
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
    return out, advice(out)


def advice(out):
    # The weekly window is the binding cap: never let the 5h window push it over.
    wk, fh = out.get("7d", {}).get("status"), out.get("5h", {}).get("status")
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
        data = fetch()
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
