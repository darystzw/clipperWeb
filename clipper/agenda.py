"""Start saved clip jobs when their time arrives. The web app must be open; overdue jobs run on the next launch."""
import json
import time
from datetime import datetime, timedelta


def _next_run(ts, repeat, now):
    dt = datetime.fromtimestamp(ts)
    now_dt = datetime.fromtimestamp(now)
    step = timedelta(days=1)
    while True:
        dt += step
        if repeat == "weekdays" and dt.weekday() >= 5:
            continue
        if dt > now_dt:
            return dt.timestamp()


def parse_when(value, now=None):
    """A unix time, or a local datetime such as 2026-11-27T09:00 from the schedule field."""
    now = time.time() if now is None else now
    if value is None or value == "":
        raise ValueError("pick a date and time")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("could not read that date and time")
    if isinstance(value, (int, float)):
        ts = float(value)
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip())
        except ValueError:
            raise ValueError("could not read that date and time")
        ts = dt.timestamp()  # a value without a timezone is this computer's local time
    if ts < now - 90:
        raise ValueError("that time is already past")
    if ts > now + 366 * 86400:
        raise ValueError("pick a time within the next year")
    return ts


def fire_due(db, jobs, now=None):
    """Start every pending job whose time has come. Failures are stored on the row and do not stop the others."""
    now = time.time() if now is None else now
    started = []
    for row in db.claim_due(now):
        try:
            opts = json.loads(row["opts"])
            desc = jobs.start(row["kind"], opts)
        except Exception as e:
            db.finish_schedule(row["id"], "failed", error=str(e))
            continue
        db.finish_schedule(row["id"], "started", job_id=desc["id"])
        repeat = row["repeat"] if "repeat" in row.keys() else "once"
        if repeat in ("daily", "weekdays"):
            created_by = row["created_by"] if "created_by" in row.keys() else None
            db.add_schedule(row["kind"], _next_run(row["run_at"], repeat, now), opts, created_by=created_by, repeat=repeat)
        started.append(desc)
    return started
