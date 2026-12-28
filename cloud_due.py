"""Decide whether a scheduled cloud run should scan (GitHub's scheduler runs late or skips,
so the workflow tries every hour and this lets only one try per slot spend requests).

Slots (Eastern time): 5:30 pm daily, plus 2:45 pm on Sundays for the late NFL games.
A slot stays open for 5 hours or until the next slot starts. Runs started by hand always scan.
Writes run=true/false to $GITHUB_OUTPUT. Set EV_NOW (ISO time) to test.
"""
import datetime as dt
import os
import sqlite3
import sys
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DAILY = [(17, 30)]   # midday scan dropped Dec 14 to fit Fanatics + Circa in the budget
SUNDAY = [(14, 45)]
OPEN_HOURS = 5
# Scheduled runs skip before this date (ET), e.g. when the month's API requests are used up.
PAUSE_UNTIL = dt.date(2027, 1, 1)


def slot_start(now):
    starts = []
    for d in (now.date() - dt.timedelta(days=1), now.date()):
        for h, m in DAILY + (SUNDAY if d.weekday() == 6 else []):
            starts.append(dt.datetime(d.year, d.month, d.day, h, m, tzinfo=ET))
    past = [s for s in starts if s <= now]
    return max(past) if past else None


def last_scan_ts(db):
    if not os.path.exists(db):
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        return con.execute("SELECT MAX(ts) FROM scans WHERE requests IS NOT NULL").fetchone()[0]
    except sqlite3.Error:
        return None


def decide(now, last_ts, event):
    if event == "workflow_dispatch":
        return True, "started by hand"
    if PAUSE_UNTIL and now.date() < PAUSE_UNTIL:
        return False, f"scheduled scans paused until {PAUSE_UNTIL:%b %d} (out of API requests this month)"
    s = slot_start(now)
    label = s.strftime("%I:%M %p").lstrip("0") if s else ""
    if s is None or now - s > dt.timedelta(hours=OPEN_HOURS):
        return False, "no scan due right now"
    if last_ts is not None and last_ts >= s.timestamp():
        return False, f"already scanned for the {label} ET slot"
    return True, f"scan for the {label} ET slot"


def main():
    now = dt.datetime.fromisoformat(os.environ["EV_NOW"]).astimezone(ET) if os.environ.get("EV_NOW") \
        else dt.datetime.now(ET)
    db = sys.argv[1] if len(sys.argv) > 1 else "ev_data/ev.sqlite"
    run, why = decide(now, last_scan_ts(db), os.environ.get("GITHUB_EVENT_NAME", ""))
    print(f"{'Scanning' if run else 'Skipping'}: {why} (now {now:%a %I:%M %p} ET)")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"run={'true' if run else 'false'}\n")


if __name__ == "__main__":
    main()
