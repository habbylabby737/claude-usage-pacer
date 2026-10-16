---
name: usage-pacer
description: Meter and pace Claude plan usage (5-hour and weekly limits). Use at the start of long or parallel work, at regular check-ins during it, and whenever deciding whether to launch, pause or stagger subagents. Checks live utilization and says whether to speed up, hold, ease off or stop.
---

# Usage Pacer

Goal: use as much of the plan as possible before each reset without hitting the limit.
Default ceiling is 90% of both the 5-hour and weekly windows, leaving 10% headroom for
surprises and unrelated use.

## Check usage

Run the meter (stdlib Python 3, no installs):

```
python3 ~/.claude/skills/usage-pacer/usage.py
```

Example output:

```
5h  used  15%  target  63%  BEHIND     resets in 1h28m (Fri 6:00 PM)  room 50.7%/h
7d  used  41%  target  39%  ON PACE    resets in 3d 22h (Tue 3:00 PM)  room 0.5%/h
advice: SPEED UP: capacity is going unused. Add one parallel task or do more yourself.
```

Add `--json` for machine-readable output. Never read the credentials file or Keychain
entry yourself, and never print the token. The script handles it and outputs only usage.

## How the pace line works

For each window, `target = cap x (elapsed time / window length)`. A 5-hour window with a
90% cap targets 45% at the halfway mark. Within +/-5 points of the line counts as on pace.

## Pacing rules

1. **Weekly comes first.** It is the binding limit. Never use spare 5-hour room if that
   would push weekly past its cap before the weekly reset.
2. **Steady burn, not bursts.** Adjust by one parallel task at a time. Don't launch many
   subagents at once, and don't kill everything in a panic.
3. **Act on the advice line:**
   - `SPEED UP` (behind pace): launch one more parallel task, or take on more work directly.
     Idle capacity is wasted capacity, so don't sit waiting.
   - `HOLD` (on pace): keep the current workload.
   - `EASE OFF` (ahead on 5h): pause or stagger one parallel task.
   - `SLOW DOWN` (ahead on weekly): cheap checks and essential work only.
   - `WAIT` / `STOP` (at a cap): finish the current step, then pause until the reset shown.
4. **Landing near the cap right at a reset is the goal, not a breach.** A small overshoot
   in the last few minutes of a window is fine. Don't throttle hard at the finish line.
5. **Check on a cadence.** Re-run the meter about every 15 minutes during long work, and
   before every decision to launch or stop a subagent.

## Configuration

Set environment variables to change the defaults:

| Variable | Default | Meaning |
|---|---|---|
| `PACER_CAP_5H` | 90 | Ceiling for the 5-hour window, percent |
| `PACER_CAP_7D` | 90 | Ceiling for the weekly window, percent |
| `PACER_TOLERANCE` | 5 | Points either side of the pace line counted as on pace |

If the meter errors with "token rejected", run any `claude` command to refresh the login
and retry. If it errors otherwise, fall back to asking the user to run `/usage`.
