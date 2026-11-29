"""Who may use the app and what each person may do.

Model (simple now, room to grow):
    company   = one client configuration (one deployment per company today; every saved row is already keyed by
                company in the permanent store, so several companies can share one database later)
    member    = a person (email) in that company with ONE role
    role      = a named bundle of permissions; the app checks permissions, never role names, so roles can change
                without touching the screens

Sign-in modes (chosen by what is configured, strongest first):
    sso       Google (or any OpenID provider) through Streamlit's own login. We never see or store passwords.
              Only emails that are members (or in ADMIN_EMAILS) get in.
    password  one shared APP_PASSWORD protects the link (interim, before sign-in is set up); everyone gets
              APP_PASSWORD_ROLE (default approver). Approvals are logged as "shared login".
    open      nothing configured: demo mode, everyone is admin. The app says so on every page.

Every approval, rejection, rule change and sign-off is recorded with the signed-in person's email.
"""
from __future__ import annotations

import os
from datetime import datetime

import pandas as pd

from .. import db

PERMISSIONS = {
    "view": "See dashboards and decisions",
    "ask": "Ask agents questions (uses AI credit)",
    "answer": "Answer the agents' questions about the business",
    "run_routines": "Run the agent routines now",
    "forward": "Forward an issue to another role, dismiss or close it",
    "approve": "Approve or reject recommendations and actions (emails, POs, markdowns)",
    "edit_rules": "Change business rules, sign off definitions",
    "edit_schedule": "Change when the agents run",
    "manage_members": "Add people and change their roles",
    "see_costs": "See AI spend and usage",
}
ROLES = {
    "viewer": ["view"],
    "manager": ["view", "ask", "answer", "run_routines", "forward"],
    "approver": ["view", "ask", "answer", "run_routines", "forward", "approve", "see_costs"],
    "admin": list(PERMISSIONS),
}
ROLE_HELP = {
    "viewer": "sees everything, changes nothing",
    "manager": "asks agents, answers their questions, runs routines",
    "approver": "manager + approves recommendations and actions",
    "admin": "everything, including rules, schedule and people",
}


def ensure(conn) -> None:
    conn.execute("""create table if not exists members (email text primary key, name text, role text, active integer,
                    added_by text, added_at text)""")
    conn.commit()


def _admins() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}


def members(conn) -> pd.DataFrame:
    ensure(conn)
    return db.read(conn, "select * from members order by role, email")


def add_member(conn, email: str, role: str, name: str = "", by: str = "") -> dict:
    email = (email or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("enter a full email address")
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    ensure(conn)
    conn.execute("insert or replace into members values (?,?,?,1,?,?)",
                 (email, name.strip(), role, by, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    return dict(email=email, role=role)


def set_active(conn, email: str, active: bool, by: str = "") -> None:
    email = email.strip().lower()
    if not active and email in _admins():
        raise ValueError("this person is an admin set in the app's secrets (ADMIN_EMAILS); remove them there")
    ensure(conn)
    conn.execute("update members set active = ?, added_by = ? where email = ?", (int(active), by, email))
    conn.commit()


def member(conn, email: str) -> dict | None:
    """The signed-in person as a member, or None if they may not enter."""
    email = (email or "").strip().lower()
    if not email:
        return None
    if email in _admins():
        return dict(email=email, name="", role="admin")
    ensure(conn)
    r = conn.execute("select email, name, role, active from members where email = ?", (email,)).fetchone()
    if r is None or not r[3]:
        return None
    return dict(email=r[0], name=r[1] or "", role=r[2] if r[2] in ROLES else "viewer")


def can(user: dict | None, permission: str) -> bool:
    return bool(user) and permission in ROLES.get(user.get("role", ""), [])


def mode(sso_configured: bool) -> str:
    if sso_configured:
        return "sso"
    if os.environ.get("APP_PASSWORD"):
        return "password"
    return "open"


def check_password(given: str) -> bool:
    import hmac
    want = os.environ.get("APP_PASSWORD", "")
    return bool(want) and hmac.compare_digest(given.encode(), want.encode())


def shared_user() -> dict:
    role = os.environ.get("APP_PASSWORD_ROLE", "approver")
    return dict(email="shared login", name="", role=role if role in ROLES else "approver")


DEMO_USER = dict(email="demo (open link)", name="", role="admin")
