"""When the agents run on their own: a schedule the owner sets, checked by a "tick".

Schedule (saved per client, editable in the app; the client file gives the starting value):
    mode "times"  run at fixed times of day         times = ["07:30", "13:00", "19:00"]
    mode "every"  run every N hours inside a window  every_hours = 3, window = 07:00-22:00
    days          which weekdays (default all), tz  the client's time zone (default Asia/Kolkata)
    email_summary after a run with new items, email the owner a short summary (needs an email account)

A tick asks: has a scheduled time passed since the last run? If yes, run the routine once (however many times were
missed) and log it. Ticks come from two places, so the schedule holds whether or not anyone has the app open:
    1. GitHub Actions every 15 minutes (python -m retail_intel tick), sharing state through Supabase
    2. the app itself when someone opens it (catch-up)
A run never sends anything external on its own: it proposes, and proposals wait for approval (autonomy rules).
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone

import pandas as pd

from .. import db

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT = dict(enabled=True, mode="times", times=["07:30"], every_hours=4, window_start="07:00", window_end="21:00",
               days=DAYS, tz="Asia/Kolkata", email_summary=False)


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:                                    # no time-zone database: India has one fixed offset
        return timezone(timedelta(hours=5, minutes=30)) if name == "Asia/Kolkata" else timezone.utc


def ensure(conn) -> None:
    conn.execute("create table if not exists ui_prefs (key text primary key, value text)")
    conn.execute("""create table if not exists routine_runs (ts text, slot text, trigger text, source text,
                    new_items integer, summary text)""")
    conn.commit()


def _hhmm(s: str) -> time:
    h, m = str(s).strip().split(":")
    return time(int(h), int(m))


def clean(s: dict) -> dict:
    """Validate a schedule; raises ValueError with a plain reason."""
    out = {**DEFAULT, **{k: v for k, v in (s or {}).items() if k in DEFAULT}}
    if out["mode"] not in ("times", "every"):
        raise ValueError("mode must be 'times' or 'every'")
    try:
        out["times"] = sorted({_hhmm(t).strftime("%H:%M") for t in out["times"] if str(t).strip()})
        ws, we = _hhmm(out["window_start"]), _hhmm(out["window_end"])
    except Exception:
        raise ValueError("times must look like 07:30 (24-hour clock)")
    if out["mode"] == "times" and not out["times"]:
        raise ValueError("give at least one time")
    out["every_hours"] = int(out["every_hours"])
    if not 1 <= out["every_hours"] <= 24:
        raise ValueError("every_hours must be between 1 and 24")
    if we <= ws:
        raise ValueError("the window must end after it starts")
    out["days"] = [d for d in DAYS if d in [x.lower()[:3] for x in out["days"]]] or DAYS
    out["window_start"], out["window_end"] = ws.strftime("%H:%M"), we.strftime("%H:%M")
    return out


def get(conn, client=None) -> dict:
    ensure(conn)
    r = conn.execute("select value from ui_prefs where key = 'schedule'").fetchone()
    base = getattr(client, "schedule", None) or {}
    return clean({**base, **(json.loads(r[0]) if r else {})})


def save(conn, s: dict) -> dict:
    s = clean(s)
    ensure(conn)
    conn.execute("insert or replace into ui_prefs values ('schedule', ?)", (json.dumps(s),))
    conn.commit()
    return s


def times_of_day(s: dict) -> list[time]:
    if s["mode"] == "times":
        return [_hhmm(t) for t in s["times"]]
    out, t = [], datetime.combine(date.today(), _hhmm(s["window_start"]))
    end = datetime.combine(date.today(), _hhmm(s["window_end"]))
    while t <= end:
        out.append(t.time())
        t += timedelta(hours=s["every_hours"])
    return out


def slots(s: dict, start: datetime, end: datetime) -> list[datetime]:
    """Scheduled run times between start and end (aware datetimes, the schedule's time zone)."""
    tz = _tz(s["tz"])
    start, end = start.astimezone(tz), end.astimezone(tz)
    out, d = [], start.date()
    while d <= end.date():
        if DAYS[d.weekday()] in s["days"]:
            for t in times_of_day(s):
                x = datetime.combine(d, t, tzinfo=tz)
                if start <= x <= end:
                    out.append(x)
        d += timedelta(days=1)
    return out


def last_slot(s: dict, now: datetime) -> datetime | None:
    past = slots(s, now - timedelta(days=8), now)
    return past[-1] if past else None


def next_slot(s: dict, now: datetime) -> datetime | None:
    fut = slots(s, now + timedelta(seconds=1), now + timedelta(days=8))
    return fut[0] if fut else None


def runs(conn, limit: int = 20) -> pd.DataFrame:
    ensure(conn)
    return db.read(conn, "select * from routine_runs order by ts desc limit ?", (limit,))


def due(conn, s: dict, now: datetime) -> datetime | None:
    """The scheduled time that has passed without a run, if any."""
    if not s["enabled"]:
        return None
    slot = last_slot(s, now)
    if slot is None:
        return None
    last = conn.execute("select max(ts) from routine_runs where trigger != 'manual'").fetchone()[0]
    return slot if last is None or datetime.fromisoformat(last) < slot else None


def run_routine(conn, client, agents, trigger: str = "manual", source: str = "app", slot: datetime | None = None,
                mailer=None, now: datetime | None = None) -> dict:
    """Check outcomes, run the playbooks, log the run; optionally email the owner a summary."""
    from ..actions import check_outcomes
    from .playbooks import run_playbooks
    ensure(conn)
    now = now or datetime.now(timezone.utc)
    try:
        check_outcomes(conn)
    except Exception:
        pass
    log = run_playbooks(conn, client, agents, mailer)
    new = log[log["new"]] if len(log) else log
    try:                                                     # issues: snapshot numbers, close what is gone, reopen
        from .issues import refresh
        issue_changes = refresh(conn, client, agents)
    except Exception:
        issue_changes = {}
    summary = "; ".join(f"{r['agent']}: {r['did']} ({r['detail']})" for _, r in new.iterrows())[:2000] or "nothing new"
    conn.execute("insert into routine_runs values (?,?,?,?,?,?)",
                 (now.astimezone(timezone.utc).isoformat(timespec="seconds"), slot.isoformat() if slot else "",
                  trigger, source, len(new), summary))
    conn.commit()
    emailed = ""
    s = get(conn, client)
    if s["email_summary"] and len(new):
        emailed = _email_owner(conn, client, new, mailer)
    return dict(new_items=len(new), summary=summary, log=log, emailed=emailed, issues=issue_changes)


def _email_owner(conn, client, new: pd.DataFrame, mailer=None) -> str:
    """A note to the owner (not an external action: it goes only to the owner in the directory)."""
    from .action_engine import Mailer, resolve
    try:
        key, name, email = resolve(client, "people:owner")
    except ValueError:
        return "no owner in the directory"
    lines = "\n".join(f"- {r['detail']}" for _, r in new.iterrows())
    a = dict(to_name=name, to_email=email, subject=f"{len(new)} new items from your agents",
             body=f"Hello {name},\n\nThe agents' scheduled run found {len(new)} new items. Everything that would reach "
                  f"anyone outside waits for your approval in the app (Decisions).\n\n{lines}\n\nRetail Intelligence AI",
             attachment_csv="", attachment_name="")
    try:
        delivery, result = (mailer or Mailer.from_env()).send(a)
        return f"{delivery}: {result}"
    except Exception as e:
        return f"email failed: {type(e).__name__}"


def tick(conn, client, agents, source: str = "app", now: datetime | None = None, mailer=None) -> dict | None:
    """Run the routine if a scheduled time has passed since the last run. Returns the run, or None."""
    now = now or datetime.now(timezone.utc)
    s = get(conn, client)
    slot = due(conn, s, now)
    if slot is None:
        return None
    return run_routine(conn, client, agents, "schedule", source, slot, mailer, now)


def describe(s: dict) -> str:
    days = "every day" if len(s["days"]) == 7 else ", ".join(d.title() for d in s["days"])
    if not s["enabled"]:
        return "Off: the agents run only when you press Run agent routines."
    if s["mode"] == "times":
        return f"At {', '.join(s['times'])} ({s['tz']}), {days}."
    return f"Every {s['every_hours']} h from {s['window_start']} to {s['window_end']} ({s['tz']}), {days}."
