"""Actions: things that reach people or systems outside the app (an email to a team, a PO file, a note to a vendor).

Rules that make this safe enough to sell:
  1. Recipients come ONLY from the client's directory (people and vendors). An address written by the AI is refused.
  2. The rows an action carries come from a named work list built by Python. The AI can choose the list, never the rows.
  3. Every action is PROPOSED first. It is sent only after approval, unless the agent's autonomy is L4 and the action
     is low risk. Payments are not an action type at all.
  4. Each action has a key: proposing the same thing twice returns the existing one; approving twice sends once.
  5. Everything is logged in action_events: who proposed, who approved, what was sent, where, when.
  6. No email account configured, or a reserved ".example" address: the email goes to the OUTBOX (kept, viewable,
     downloadable) instead of being sent. DEMO_EMAIL_TO redirects every real send to one inbox for demos.

Lifecycle:  proposed -> approved -> sent | failed        proposed -> rejected
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import smtplib
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage

import pandas as pd

from .. import db
from .registry import ACTIONS, WORKLISTS, load_plugins

RISK_AUTONOMY = {"low": 4, "medium": 5, "high": 9}   # minimum agent autonomy to send without approval (9 = never)


# ------------------------------------------------------------------------------------------------ action types
@dataclass
class Draft:
    to_key: str
    to_name: str
    to_email: str
    subject: str
    body: str
    attachment_name: str = ""
    attachment_csv: str = ""
    items: int = 0


class ActionType:
    name = ""
    label = ""
    risk = "low"
    description = ""
    params: dict = {}                  # JSON schema properties the agent may fill

    def draft(self, conn, client, payload: dict) -> Draft:
        raise NotImplementedError


def resolve(client, to: str) -> tuple[str, str, str]:
    """'people:warehouse_lead' or 'vendor:V01' -> (key, name, email). Anything else is refused."""
    kind, _, key = (to or "").partition(":")
    book = {"people": client.directory.get("people", {}), "vendor": client.directory.get("vendors", {})}.get(kind)
    if book is None or key not in book:
        known = [f"people:{k}" for k in client.directory.get("people", {})] + \
                [f"vendor:{k}" for k in client.directory.get("vendors", {})]
        raise ValueError(f"'{to}' is not in the directory. Allowed: {known}")
    entry = book[key]
    return f"{kind}:{key}", entry.get("name", key), entry["email"]


def worklist_rows(conn, client, name: str, where: dict | None = None) -> tuple[pd.DataFrame, dict]:
    load_plugins()
    wl = WORKLISTS.get(name)
    df = wl["fn"](conn, client)
    for col, val in (where or {}).items():
        if col in df.columns:
            df = df[df[col] == val]
    return df.reset_index(drop=True), wl


def to_csv(df: pd.DataFrame) -> str:
    buf = io.StringIO()
    df.to_csv(buf, index=False)
    return buf.getvalue()


def table_preview(df: pd.DataFrame, cols: list[str] | None = None, n: int = 10) -> str:
    if df.empty:
        return "(no rows)"
    d = df[[c for c in (cols or df.columns) if c in df.columns]].head(n)
    lines = ["  " + " | ".join(str(c) for c in d.columns)]
    lines += ["  " + " | ".join(str(v) for v in row) for row in d.itertuples(index=False)]
    if len(df) > n:
        lines.append(f"  ... and {len(df) - n} more (full list attached)")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ the queue
def ensure(conn) -> None:
    conn.execute("""create table if not exists actions (
        id integer primary key autoincrement, key text unique, created_at text, agent text, type text, title text,
        to_key text, to_name text, to_email text, subject text, body text, attachment_name text, attachment_csv text,
        items integer, payload text, case_id integer, status text, decided_by text, decided_at text, note text,
        sent_at text, delivery text, result text)""")
    conn.execute("create table if not exists action_events (action_id integer, ts text, event text, actor text, note text)")
    conn.commit()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _event(conn, action_id: int, event: str, actor: str, note: str = "") -> None:
    conn.execute("insert into action_events values (?,?,?,?,?)", (action_id, _now(), event, actor, note))


def propose(conn, client, agent: str, action: str, payload: dict, title: str = "", case_id: int | None = None,
            key: str | None = None, autonomy: int = 1, mailer=None) -> dict:
    """Create (or find) a proposed action. Returns {id, status, subject, to, existing}."""
    load_plugins()
    ensure(conn)
    at = ACTIONS.get(action)
    key = key or hashlib.sha1(json.dumps([action, payload], sort_keys=True, default=str).encode()).hexdigest()[:20]
    row = conn.execute("select id, status, subject, to_name from actions where key = ?", (key,)).fetchone()
    if row and row[1] != "rejected":
        return dict(id=row[0], status=row[1], subject=row[2], to=row[3], existing=True)
    d = at.draft(conn, client, payload)
    if row:                                                      # was rejected: propose again under a fresh key
        key = f"{key}-{int(datetime.now().timestamp())}"
    cur = conn.execute("""insert into actions (key, created_at, agent, type, title, to_key, to_name, to_email, subject,
                          body, attachment_name, attachment_csv, items, payload, case_id, status)
                          values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'proposed')""",
                       (key, _now(), agent, action, title or d.subject, d.to_key, d.to_name, d.to_email, d.subject, d.body,
                        d.attachment_name, d.attachment_csv, d.items, json.dumps(payload, default=str), case_id))
    aid = cur.lastrowid
    try:                                                         # file it under its issue (one thread per problem)
        from .issues import ensure as ensure_issues, link_key
        ensure_issues(conn)
        conn.execute("update actions set issue_key = ? where id = ?", (link_key(conn, action, payload, case_id=case_id), aid))
    except Exception:
        pass
    _event(conn, aid, "proposed", agent, title or d.subject)
    conn.commit()
    if autonomy >= RISK_AUTONOMY.get(at.risk, 9):              # L4 and low risk: no human step needed
        approve(conn, aid, f"{agent} (autonomy L{autonomy})", "sent within the agent's limits", mailer)
    return dict(id=aid, status=get(conn, aid)["status"], subject=d.subject, to=d.to_name, existing=False)


def get(conn, action_id: int) -> dict:
    ensure(conn)
    df = db.read(conn, "select * from actions where id = ?", (int(action_id),))
    if df.empty:
        raise ValueError(f"no action #{action_id}")
    return df.iloc[0].to_dict()


def list_actions(conn, status: str | None = None, agent: str | None = None) -> pd.DataFrame:
    ensure(conn)
    sql, params = "select * from actions where 1=1", []
    if status:
        sql += " and status = ?"; params.append(status)
    if agent:
        sql += " and agent = ?"; params.append(agent)
    return db.read(conn, sql + " order by id desc", tuple(params))


def events(conn, action_id: int | None = None) -> pd.DataFrame:
    ensure(conn)
    if action_id is None:
        return db.read(conn, "select * from action_events order by ts desc")
    return db.read(conn, "select * from action_events where action_id = ? order by ts", (int(action_id),))


def approve(conn, action_id: int, by: str, note: str = "", mailer=None) -> dict:
    """Approve and send. Approving something already sent does nothing (sent once, ever)."""
    a = get(conn, action_id)
    if a["status"] in ("sent", "failed", "rejected"):
        return a
    conn.execute("update actions set status='approved', decided_by=?, decided_at=?, note=? where id=?",
                 (by, _now(), note, int(action_id)))
    _event(conn, action_id, "approved", by, note)
    conn.commit()
    mailer = mailer or Mailer.from_env()
    try:
        delivery, result = mailer.send(a)
        conn.execute("update actions set status='sent', sent_at=?, delivery=?, result=? where id=?",
                     (_now(), delivery, result, int(action_id)))
        _event(conn, action_id, "sent", "system", f"{delivery}: {result}")
        hook = getattr(ACTIONS.get(a["type"]), "on_approve", None)
        if hook:                                                 # e.g. an approved markdown becomes an approved offer
            hook(conn, get(conn, action_id))
            _event(conn, action_id, "applied", "system", "recorded in the system after approval")
        from .ledger import record_safely                        # what we expect it to do, and when to judge it
        record_safely(conn, "action", action_id)
    except Exception as e:                                       # never lose the action: it stays visible as failed
        conn.execute("update actions set status='failed', result=? where id=?", (f"{type(e).__name__}: {e}", int(action_id)))
        _event(conn, action_id, "failed", "system", f"{type(e).__name__}: {e}")
    conn.commit()
    if a.get("case_id"):
        from .cases import add_event
        add_event(conn, int(a["case_id"]), by, "action", f"Action #{action_id} approved: {a['subject']}")
    return get(conn, action_id)


def reject(conn, action_id: int, by: str, note: str = "") -> dict:
    a = get(conn, action_id)
    if a["status"] != "proposed":
        return a
    conn.execute("update actions set status='rejected', decided_by=?, decided_at=?, note=? where id=?",
                 (by, _now(), note, int(action_id)))
    _event(conn, action_id, "rejected", by, note)
    conn.commit()
    return get(conn, action_id)


# ------------------------------------------------------------------------------------------------ sending
@dataclass
class Mailer:
    host: str = ""
    port: int = 587
    user: str = ""
    password: str = ""
    sender: str = ""
    redirect_to: str = ""
    sent: list = field(default_factory=list)       # what was handed to SMTP (tests read this)

    @classmethod
    def from_env(cls) -> "Mailer":
        return cls(host=os.environ.get("SMTP_HOST", ""), port=int(os.environ.get("SMTP_PORT", "587") or 587),
                   user=os.environ.get("SMTP_USER", ""), password=os.environ.get("SMTP_PASSWORD", ""),
                   sender=os.environ.get("SMTP_FROM", "") or os.environ.get("SMTP_USER", ""),
                   redirect_to=os.environ.get("DEMO_EMAIL_TO", ""))

    def message(self, a: dict, to_addr: str) -> EmailMessage:
        m = EmailMessage()
        m["From"], m["To"] = self.sender or "retail-intelligence@localhost", to_addr
        original = f"{a['to_name']} <{a['to_email']}>"
        m["Subject"] = (f"[DEMO for {a['to_name']}] " if to_addr != a["to_email"] else "") + a["subject"]
        body = a["body"]
        if to_addr != a["to_email"]:
            body = f"(Demo: this would have gone to {original}.)\n\n" + body
        m.set_content(body)
        if a.get("attachment_csv"):
            m.add_attachment(a["attachment_csv"].encode(), maintype="text", subtype="csv", filename=a["attachment_name"])
        return m

    def send(self, a: dict) -> tuple[str, str]:
        to_addr = self.redirect_to or a["to_email"]
        if not self.host:
            return "outbox", "kept in the outbox (no email account set up; nothing was emailed)"
        if to_addr.endswith(".example"):
            return "outbox", "kept in the outbox (demo address; set DEMO_EMAIL_TO to receive demo emails)"
        msg = self.message(a, to_addr)
        with smtplib.SMTP(self.host, self.port, timeout=20) as s:
            s.starttls()
            if self.user:
                s.login(self.user, self.password)
            s.send_message(msg)
        self.sent.append(msg)
        return ("emailed (demo redirect)" if self.redirect_to else "emailed"), f"to {to_addr}"
