"""Who receives the agents' emails: the client file gives the roles (warehouse lead, customer care lead, vendors);
the admin sets the real names and addresses in the app. Edits are saved in the private database (Supabase), never in
the public code, and override the file."""
from __future__ import annotations

import pandas as pd

from .. import db


def ensure(conn) -> None:
    conn.execute("""create table if not exists directory_entries (kind text, key text, name text, email text,
                    updated_by text, updated_at text, primary key (kind, key))""")
    conn.commit()


def apply(conn, client) -> None:
    """Merge saved edits into the client's directory (call after restoring state, before any action is drafted)."""
    ensure(conn)
    book = {"people": dict(client.directory.get("people", {})), "vendors": dict(client.directory.get("vendors", {}))}
    for _, r in db.read(conn, "select * from directory_entries").iterrows():
        kind = "vendors" if r["kind"] == "vendor" else "people"
        book[kind][r["key"]] = {**book[kind].get(r["key"], {}), "name": r["name"], "email": r["email"]}
    client.directory = {**client.directory, **book}


def table(client) -> pd.DataFrame:
    rows = [dict(kind="people", key=k, name=v.get("name", k), email=v.get("email", "")) for k, v in
            client.directory.get("people", {}).items()]
    rows += [dict(kind="vendor", key=k, name=v.get("name", k), email=v.get("email", "")) for k, v in
             client.directory.get("vendors", {}).items()]
    return pd.DataFrame(rows, columns=["kind", "key", "name", "email"])


def save(conn, client, kind: str, key: str, name: str, email: str, by: str = "") -> None:
    from datetime import datetime
    email = (email or "").strip()
    if "@" not in email or "." not in email.split("@")[-1] or " " in email:
        raise ValueError("enter a full email address")
    if kind not in ("people", "vendor"):
        raise ValueError("kind must be people or vendor")
    ensure(conn)
    conn.execute("insert or replace into directory_entries values (?,?,?,?,?,?)",
                 (kind, key.strip(), name.strip() or key, email, by, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    apply(conn, client)
