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
    accounts  our own sign-in: the admin signs in with ADMIN_EMAILS + ADMIN_PASSWORD (Secrets) and adds people with a
              first password; each person chooses their own password on first sign-in. Passwords are stored only as
              salted PBKDF2 hashes. "Keep me signed in" leaves a random token in the browser; the server keeps only
              its hash, so it can be revoked (sign out, password reset, access removed). 5 wrong tries lock the
              account for 15 minutes.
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
    have = {r[1] for r in conn.execute("pragma table_info(members)")}
    for col, typ in (("pw_hash", "text"), ("must_change", "integer"), ("failed", "integer"), ("locked_until", "text"),
                     ("last_login", "text")):
        if col not in have:
            conn.execute(f"alter table members add column {col} {typ}")
    conn.execute("""create table if not exists login_sessions (token_hash text primary key, email text, created_at text,
                    expires_at text, last_seen text)""")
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
    conn.execute("""insert into members (email, name, role, active, added_by, added_at) values (?,?,?,1,?,?)
                    on conflict(email) do update set name = excluded.name, role = excluded.role, active = 1,
                    added_by = excluded.added_by""",
                 (email, name.strip(), role, by, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    return dict(email=email, role=role)


def set_active(conn, email: str, active: bool, by: str = "") -> None:
    email = email.strip().lower()
    if not active and email in _admins():
        raise ValueError("this person is an admin set in the app's secrets (ADMIN_EMAILS); remove them there")
    ensure(conn)
    conn.execute("update members set active = ?, added_by = ? where email = ?", (int(active), by, email))
    if not active:
        end_all_sessions(conn, email)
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
    if os.environ.get("ADMIN_PASSWORD") and _admins():
        return "accounts"
    if os.environ.get("APP_PASSWORD"):
        return "password"
    return "open"


# ------------------------------------------------------------------------------------------------ own accounts
import hashlib
import hmac
import secrets
from datetime import timedelta

ITERATIONS = 200_000
MIN_PASSWORD = 10
MAX_TRIES, LOCK_MINUTES = 5, 15
REMEMBER_DAYS = 30


def hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str | None) -> bool:
    try:
        _, it, salt, h = (stored or "").split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


def password_problem(pw: str) -> str | None:
    if len(pw or "") < MIN_PASSWORD:
        return f"use at least {MIN_PASSWORD} characters"
    if pw.lower() == pw or pw.upper() == pw or not any(c.isdigit() for c in pw):
        return "mix upper- and lower-case letters and at least one number"
    return None


def first_password() -> str:
    """A readable first password for the admin to pass on (the person changes it on first sign-in)."""
    words = ["Mango", "River", "Cedar", "Amber", "Lotus", "Pearl", "Tiger", "Coral", "Maple", "Saffron"]
    return f"{secrets.choice(words)}-{secrets.choice(words).lower()}-{secrets.randbelow(900) + 100}"


def set_password(conn, email: str, pw: str, must_change: bool = False, by: str = "") -> None:
    """Set a password. A first password from the admin must be changed at first sign-in; resetting signs the person
    out of every browser."""
    email = email.strip().lower()
    if not must_change:
        prob = password_problem(pw)
        if prob:
            raise ValueError(prob)
    ensure(conn)
    if conn.execute("select 1 from members where email = ?", (email,)).fetchone() is None:
        raise ValueError("add the person first")
    conn.execute("update members set pw_hash = ?, must_change = ?, failed = 0, locked_until = null where email = ?",
                 (hash_password(pw), int(must_change), email))
    end_all_sessions(conn, email)
    conn.commit()


def sign_in(conn, email: str, pw: str, now: datetime | None = None) -> tuple[dict | None, str]:
    """Check an email and password. Returns (user, '') or (None, reason). The admin in Secrets always works with
    ADMIN_PASSWORD, so the company can never lock itself out."""
    now = now or datetime.now()
    email = (email or "").strip().lower()
    ensure(conn)
    admin_pw = os.environ.get("ADMIN_PASSWORD", "")
    if email in _admins() and admin_pw and hmac.compare_digest(pw.encode(), admin_pw.encode()):
        conn.execute("""insert into members (email, name, role, active, added_by, added_at) values (?, '', 'admin', 1,
                        'secrets', ?) on conflict(email) do update set role = 'admin', active = 1""",
                     (email, now.isoformat(timespec="seconds")))
        conn.execute("update members set last_login = ? where email = ?", (now.isoformat(timespec="seconds"), email))
        conn.commit()
        return dict(email=email, name="", role="admin", must_change=False), ""
    r = conn.execute("select name, role, active, pw_hash, must_change, failed, locked_until from members where email = ?",
                     (email,)).fetchone()
    if r is None or not r[2] or not r[3]:
        verify_password(pw, hash_password("x"))           # same time whether or not the person exists
        return None, "That email and password do not match. Ask your admin if you have not been added yet."
    if r[6] and now < datetime.fromisoformat(r[6]):
        mins = max(1, int((datetime.fromisoformat(r[6]) - now).total_seconds() // 60) + 1)
        return None, f"Too many wrong tries. Try again in {mins} minute{'s' if mins > 1 else ''}."
    if not verify_password(pw, r[3]):
        failed = (r[5] or 0) + 1
        lock = (now + timedelta(minutes=LOCK_MINUTES)).isoformat(timespec="seconds") if failed >= MAX_TRIES else None
        conn.execute("update members set failed = ?, locked_until = ? where email = ?", (0 if lock else failed, lock, email))
        conn.commit()
        return None, ("Too many wrong tries: locked for 15 minutes." if lock
                      else "That email and password do not match.")
    conn.execute("update members set failed = 0, locked_until = null, last_login = ? where email = ?",
                 (now.isoformat(timespec="seconds"), email))
    conn.commit()
    return dict(email=email, name=r[0] or "", role=r[1] if r[1] in ROLES else "viewer", must_change=bool(r[4])), ""


def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(conn, email: str, days: int = REMEMBER_DAYS, now: datetime | None = None) -> str:
    """A random token for 'keep me signed in'. Only its hash is stored."""
    now = now or datetime.now()
    token = secrets.token_urlsafe(32)
    ensure(conn)
    conn.execute("insert into login_sessions values (?,?,?,?,?)",
                 (_th(token), email.strip().lower(), now.isoformat(timespec="seconds"),
                  (now + timedelta(days=days)).isoformat(timespec="seconds"), now.isoformat(timespec="seconds")))
    conn.commit()
    return token


def session_user(conn, token: str | None, now: datetime | None = None) -> dict | None:
    """Who a remembered browser belongs to, if the token is valid, unexpired and the person still has access."""
    if not token:
        return None
    now = now or datetime.now()
    ensure(conn)
    r = conn.execute("select email, expires_at from login_sessions where token_hash = ?", (_th(token),)).fetchone()
    if r is None or now >= datetime.fromisoformat(r[1]):
        return None
    m = conn.execute("select name, role, active, must_change from members where email = ?", (r[0],)).fetchone()
    if m is None or not m[2]:
        return None
    conn.execute("update login_sessions set last_seen = ? where token_hash = ?", (now.isoformat(timespec="seconds"), _th(token)))
    conn.commit()
    role = "admin" if r[0] in _admins() else (m[1] if m[1] in ROLES else "viewer")
    return dict(email=r[0], name=m[0] or "", role=role, must_change=bool(m[3]))


def end_session(conn, token: str | None) -> None:
    if token:
        ensure(conn)
        conn.execute("delete from login_sessions where token_hash = ?", (_th(token),))
        conn.commit()


def end_all_sessions(conn, email: str) -> None:
    conn.execute("delete from login_sessions where email = ?", (email.strip().lower(),))


def check_password(given: str) -> bool:
    import hmac
    want = os.environ.get("APP_PASSWORD", "")
    return bool(want) and hmac.compare_digest(given.encode(), want.encode())


def shared_user() -> dict:
    role = os.environ.get("APP_PASSWORD_ROLE", "approver")
    return dict(email="shared login", name="", role=role if role in ROLES else "approver")


DEMO_USER = dict(email="demo (open link)", name="", role="admin")
