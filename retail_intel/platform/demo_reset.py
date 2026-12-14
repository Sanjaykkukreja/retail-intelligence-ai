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
        return "channel" in f.readline().strip().split(",")


# A ready-built copy of the demo (files + database, synthetic data only) kept on the repo's `demo-data` branch.
# Downloading it takes seconds; building from scratch takes minutes and more memory than Streamlit's free machines
# like, which is why the app used to hang on waking. Rebuild and re-upload it whenever the demo generator changes
# (docs/15_fast_wake.md), and update the fingerprint below. RI_DEMO_BUNDLE_URL="" turns the download off.
BUNDLE_URL = ("https://raw.githubusercontent.com/Sanjaykkukreja/retail-intelligence-ai/"
              "demo-data/demo_bundle.tar.xz")
BUNDLE_SHA256 = "9780217c26c639549e9cad701cbeb99ae5ead456d7b797cce52f1ef63d8a5861"
_BUNDLE_PARTS = ("source", "truth", "glowbasket.db")


def fetch_bundle(data_dir: str | Path, with_db: bool = True, timeout: int = 60) -> str:
    """Put the ready-built demo into data_dir: the source and truth files, and (with_db) the database.
    Returns "" when done, else why not (the caller then builds from scratch). Nothing is replaced unless the
    whole download arrived intact (fingerprint checked)."""
    import hashlib
    import os
    import tarfile
    import tempfile
    import urllib.request
    url = os.environ.get("RI_DEMO_BUNDLE_URL", BUNDLE_URL)
    if not url:
        return "turned off"
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="bundle_", dir=data_dir))
    try:
        archive = tmp / "bundle.tar.xz"
        h = hashlib.sha256()
        req = urllib.request.Request(url)
        tok = os.environ.get("RI_GITHUB_TOKEN", "").strip()
        if tok and url.startswith("https://raw.githubusercontent.com/"):   # a private repo needs a read-only token
            req.add_header("Authorization", f"token {tok}")
        with urllib.request.urlopen(req, timeout=timeout) as r, archive.open("wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                f.write(chunk)
        if url == BUNDLE_URL and h.hexdigest() != BUNDLE_SHA256:
            return "the download did not match the expected copy"
        out = tmp / "x"
        with tarfile.open(archive, "r:xz") as t:
            members = [m for m in t.getmembers()
                       if m.name.split("/")[0] in _BUNDLE_PARTS and ".." not in m.name and not m.name.startswith("/")
                       and (m.isfile() or m.isdir())]
            t.extractall(out, members=members)
        archive.unlink()
        if not (out / "source").is_dir() or (with_db and not (out / "glowbasket.db").is_file()):
            return "the download was incomplete"
        for part in _BUNDLE_PARTS:
            if part == "glowbasket.db" and not with_db:
                continue
            dest = data_dir / part
            if dest.is_dir():
                shutil.rmtree(dest)
            elif dest.exists():
                dest.unlink()
            shutil.move(str(out / part), str(dest))
        return ""
    except Exception as e:                                     # offline, GitHub down, disk full: build instead
        return f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def rebuild_data(src: str | Path, truth: str | Path, db_path: str | Path, use_bundle: bool = False) -> dict:
    """Throw away the demo files and build them again, then load them. About two minutes. With use_bundle, the
    files come from the ready-built copy when it can be downloaded (much faster), and are only loaded."""
    from ..config import DEMO_SCALE
    from ..pipeline import run_pipeline
    from ..synth.extend_days import extend
    from ..synth.generate import generate
    src, truth = Path(src), Path(truth)
    if use_bundle and src.parent == truth.parent and not fetch_bundle(src.parent, with_db=False):
        return run_pipeline(src, db_path)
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
