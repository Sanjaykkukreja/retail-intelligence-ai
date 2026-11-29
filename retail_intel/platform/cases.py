"""Cases: work handed from one agent to another. A case is a shared work item with an owner, a request, the items it
is about, and a history that both agents (and the owner) can read.

    open -> accepted -> done            open -> returned (sent back with a note)

A hand-over is internal (nothing leaves the company), so agents may hand over at any autonomy level. Anything that
leaves the company is an action and waits for approval.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

import pandas as pd

from .. import db

STATUSES = ("open", "accepted", "done", "returned")


def ensure(conn) -> None:
    conn.execute("""create table if not exists cases (
        id integer primary key autoincrement, key text unique, created_at text, updated_at text, from_agent text,
        to_agent text, title text, summary text, requested text, items_json text, items integer, worklist text,
        status text, priority text)""")
    conn.execute("create table if not exists case_events (case_id integer, ts text, actor text, event text, note text)")
    conn.commit()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def add_event(conn, case_id: int, actor: str, event: str, note: str = "") -> None:
    ensure(conn)
    conn.execute("insert into case_events values (?,?,?,?,?)", (int(case_id), _now(), actor, event, note))
    conn.execute("update cases set updated_at=? where id=?", (_now(), int(case_id)))
    conn.commit()


def hand_over(conn, from_agent: str, to_agent: str, title: str, summary: str, requested: str,
              items: pd.DataFrame | list | None = None, worklist: str = "", priority: str = "normal",
              key: str | None = None, valid_agents: list[str] | None = None) -> dict:
    """Create (or find) a case in the receiving agent's inbox. Returns {id, status, existing}."""
    ensure(conn)
    if valid_agents is not None and to_agent not in valid_agents:
        raise ValueError(f"'{to_agent}' is not an active agent. Active: {valid_agents}")
    if to_agent == from_agent:
        raise ValueError("an agent cannot hand work to itself")
    rows = items.head(200).to_dict("records") if isinstance(items, pd.DataFrame) else list(items or [])[:200]
    n = len(items) if items is not None else 0
    key = key or hashlib.sha1(json.dumps([from_agent, to_agent, title], default=str).encode()).hexdigest()[:20]
    row = conn.execute("select id, status from cases where key = ?", (key,)).fetchone()
    if row:
        return dict(id=row[0], status=row[1], existing=True)
    cur = conn.execute("""insert into cases (key, created_at, updated_at, from_agent, to_agent, title, summary, requested,
                          items_json, items, worklist, status, priority) values (?,?,?,?,?,?,?,?,?,?,?, 'open', ?)""",
                       (key, _now(), _now(), from_agent, to_agent, title, summary, requested,
                        json.dumps(rows, default=str), n, worklist, priority))
    cid = cur.lastrowid
    try:                                                         # file it under its issue (one thread per problem)
        from .issues import ensure as ensure_issues, link_key
        ensure_issues(conn)
        conn.execute("update cases set issue_key = ? where id = ?",
                     (link_key(conn, worklist=worklist, items_json=json.dumps(rows, default=str)), cid))
    except Exception:
        pass
    conn.commit()
    add_event(conn, cid, from_agent, "handed over", f"to {to_agent}: {requested}")
    return dict(id=cid, status="open", existing=False)


def update(conn, case_id: int, status: str, actor: str, note: str = "") -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    ensure(conn)
    conn.execute("update cases set status=?, updated_at=? where id=?", (status, _now(), int(case_id)))
    conn.commit()
    add_event(conn, case_id, actor, status, note)
    return get(conn, case_id)


def get(conn, case_id: int) -> dict:
    ensure(conn)
    df = db.read(conn, "select * from cases where id = ?", (int(case_id),))
    if df.empty:
        raise ValueError(f"no case #{case_id}")
    return df.iloc[0].to_dict()


def list_cases(conn, to_agent: str | None = None, status: str | None = None, from_agent: str | None = None) -> pd.DataFrame:
    ensure(conn)
    sql, p = "select * from cases where 1=1", []
    for col, val in (("to_agent", to_agent), ("status", status), ("from_agent", from_agent)):
        if val:
            sql += f" and {col} = ?"; p.append(val)
    return db.read(conn, sql + " order by id desc", tuple(p))


def history(conn, case_id: int | None = None, limit: int = 50) -> pd.DataFrame:
    ensure(conn)
    if case_id is None:
        return db.read(conn, "select * from case_events order by ts desc limit ?", (limit,))
    return db.read(conn, "select * from case_events where case_id = ? order by ts", (int(case_id),))


def inbox_text(conn, agent_id: str, names: dict, limit: int = 5) -> str:
    """What the receiving agent reads in its instructions: work other agents handed to it."""
    c = list_cases(conn, to_agent=agent_id)
    c = c[c["status"].isin(["open", "accepted"])].head(limit)
    if c.empty:
        return ""
    lines = ["", "WORK HANDED TO YOU BY OTHER AGENTS (cases; mention them when relevant, update them with update_case)"]
    for _, r in c.iterrows():
        lines.append(f"- Case #{r['id']} from {names.get(r['from_agent'], r['from_agent'])} [{r['status']}]: {r['title']}. "
                     f"Asked: {r['requested']}" + (f" ({r['items']} items)" if r["items"] else ""))
    return "\n".join(lines) + "\n"
