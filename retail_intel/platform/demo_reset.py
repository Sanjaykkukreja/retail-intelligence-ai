"""Reset the demo: fresh demo data (the Rs 25 Cr profile, through the extra days) and a clean slate of issues,
actions, questions and history, so a demo can start from the same place every time.

Kept: people and their sign-ins, the email directory, each person's tiles and the schedule. Never used for a real
client (the app offers the button only on the built-in demo).
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .. import db
from .state import STATE_TABLES

KEEP = {"members", "login_sessions", "directory_entries", "ui_prefs", "agent_lessons"}   # lessons survive a reset
RESET_TABLES = [t for t in STATE_TABLES if t not in KEEP]


def is_current_scale(src: str | Path) -> bool:
    """True when the demo files are the multi-channel profile (their billing file has a channel column)."""
    p = Path(src) / "billing" / "billing_invoices.csv"
    if not p.exists():
        return False
    with p.open() as f:
        return "channel" in f.readline().split(",")


def rebuild_data(src: str | Path, truth: str | Path, db_path: str | Path) -> dict:
    """Throw away the demo files and build them again, then load them. About two minutes."""
    from ..config import DEMO_SCALE
    from ..pipeline import run_pipeline
    from ..synth.extend_days import extend
    from ..synth.generate import generate
    src, truth = Path(src), Path(truth)
    for d in (src, truth):
        if d.exists():
            shutil.rmtree(d)
    generate(src, truth, DEMO_SCALE)
    extend(src, truth)
    return run_pipeline(src, db_path)


def clear_state(conn, store=None) -> int:
    """Empty the saved work (locally and in the history store). Returns the number of local rows removed."""
    n = 0
    for t in RESET_TABLES:
        if db.table_exists(conn, t):
            n += conn.execute(f'select count(*) from "{t}"').fetchone()[0]
            conn.execute(f'drop table "{t}"')
    conn.commit()
    if store is not None:
        store.clear(RESET_TABLES)
    import pandas as pd
    from ..config import DEFAULT_CONTEXT                # business rules back to their defaults
    from .state import _ensure_local_tables
    db.write(conn, pd.DataFrame([dict(key=k, value=str(v)) for k, v in DEFAULT_CONTEXT.items()]), "business_context")
    _ensure_local_tables(conn)
    conn.commit()
    # the agents' recommendations were cleared with the rest: raise them again from today's findings, as a data
    # load would, so the issues come back (otherwise only the work lists would show until the next load)
    from ..actions import sync_recommendations
    from ..findings import run_all_findings, save_findings
    f = run_all_findings(conn)
    save_findings(conn, f)
    sync_recommendations(conn, f)
    return n
