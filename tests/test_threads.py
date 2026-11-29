"""Streamlit runs every visitor's page in its own thread, and may run a button's callback in the next run's thread.
The live app once failed with sqlite3.ProgrammingError on the Business page: a page run used a connection another
run had created in another thread (the page state was shared by every visitor)."""
import sys
import threading
from pathlib import Path

from retail_intel import db


def test_a_connection_works_from_another_thread(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    conn.execute("create table t (x)")
    err = []

    def use():
        try:
            conn.execute("insert into t values (1)")
            conn.commit()
        except Exception as e:                       # sqlite3.ProgrammingError before the fix
            err.append(e)
    t = threading.Thread(target=use)
    t.start(); t.join()
    assert not err and conn.execute("select count(*) from t").fetchone()[0] == 1


def test_page_state_is_kept_per_visitor_thread():
    sys.path.insert(0, str(Path(__file__).resolve().parent / "ui_stub"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
    try:
        import views
        views.S.__dict__.update(user={"email": "owner@brand.in"})
        seen = []
        t = threading.Thread(target=lambda: (views.S.__dict__.update(user={"email": "viewer@brand.in"}),
                                             seen.append(views.S.user["email"])))
        t.start(); t.join()
        assert seen == ["viewer@brand.in"] and views.S.user["email"] == "owner@brand.in"
    finally:
        sys.path.pop(0); sys.path.pop(0)
        for m in [m for m in sys.modules if m in ("views", "style", "streamlit")]:
            sys.modules.pop(m)
