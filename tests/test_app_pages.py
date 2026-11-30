"""Every page of the app runs, and the buttons that jump between pages land on the right page and agent.
Runs the real app file against a stand-in Streamlit in a separate process (so a real Streamlit install is untouched).
What this does NOT check: how the pages look. That needs a browser."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STUB = Path(__file__).resolve().parent / "ui_stub"

DRIVER = r'''
import json, runpy, sys
sys.path.insert(0, sys.argv[1])
import streamlit as st
out = []
for case in json.loads(sys.argv[2]):
    st.RENDERED.clear()
    st.session_state.clear(); st.session_state.update(case["state"]); st.session_state["_press"] = set(case.get("press", []))
    st.LOG.clear()
    try:
        runpy.run_path("app/streamlit_app.py", run_name="__main__")
        res = "ran"
    except st._Switch:
        res = "jumped"
    except st._Stop:
        res = "stopped"
    except Exception as e:
        res = f"error {type(e).__name__}: {e}"
    ran = [x[1][0] for x in st.LOG if x[0] == "RUN"]
    out.append(dict(res=res, ran=ran, state={k: v for k, v in {**dict(st.session_state.items()), **st.session_state.get("_goto_state", {})}.items()
                           if k in ("ask_agent", "dash_agent", "iss_role", "iss_view")},
                    chat=len(st.session_state.get("chat", []) or []), metrics=[x[1][0] for x in st.LOG if x[0] == "METRIC"],
                    expanders=[str(x[1][0]) for x in st.LOG if x[0] == "expander" and x[1]],
                    md=" ".join(str(x[1][0]) for x in st.LOG if x[0] == "markdown" and x[1]),
                    buttons=[str(x[1][0]) for x in st.LOG if x[0] == "button" and x[1]]))
print("RESULT" + json.dumps(out))
'''


def run_cases(db_path, cases, **extra_env):
    env = {**os.environ, "RI_DB_PATH": str(db_path), "ANTHROPIC_API_KEY": "", "SUPABASE_DB_URL": "", "APP_PASSWORD": "", "ADMIN_PASSWORD": "",
           **extra_env}
    r = subprocess.run([sys.executable, "-c", DRIVER, str(STUB), json.dumps(cases)], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=600)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout[-2000:] + r.stderr[-3000:]
    return json.loads(line[6:])


def test_every_page_runs_and_buttons_land_right(world, tmp_path):
    db_path = tmp_path / "app.db"
    shutil.copy(world["db_path"], db_path)
    pages = ["Today", "Ask an agent", "Role dashboards", "Issues", "Trends and stock", "Agents and data",
             "Usage and history"]
    cases = [dict(state={"_test_page": p}) for p in pages]
    cases += [dict(state={"_test_page": "Role dashboards", "dash_agent": a})
              for a in ("replenishment", "margin_control", "revenue_assurance", "customer_care")]
    cases += [dict(state={"_test_page": "Today"}, press=["ct_a_replenishment"]),
              dict(state={"_test_page": "Today"}, press=["ct_d_margin_control"]),
              dict(state={"_test_page": "Ask an agent", "ask_agent": "revenue_assurance"},
                   press=["sq_revenue_assurance_Are any paid orders stuck?"]),
              dict(state={"_test_page": "Today"}, press=["sb_run"]),           # run the agents from the side bar
              dict(state={"_test_page": "Issues"}),                                # issues listed, one per problem
              dict(state={"_test_page": "Role dashboards", "dash_agent": "customer_care"}),   # its issues
              dict(state={"_test_page": "Today"}, press=["fu_Are we growing versus last year?"]),  # story follow-up
              dict(state={"_test_page": "Issues", "issue": "wl:overdue_pos"}),     # one issue, its actions inside
              dict(state={"_test_page": "Today"}, press=["tile_go_mtd_margin_pct"]),   # margin tile -> margin desk
              dict(state={"_test_page": "Today"}, press=["tile_go_rupees_at_stake"]),  # decisions tile -> issues
              dict(state={"_test_page": "Issues", "iss_role": "chief_of_staff"}),     # chief of staff = all roles
              dict(state={"_test_page": "Role dashboards", "dash_agent": "chief_of_staff"},
                   press=["rt_chief_of_staff_gross_margin_pct_28d"])]           # role tile -> another role
    out = run_cases(db_path, cases)
    for case, o in zip(cases, out):
        assert not o["res"].startswith("error"), (case, o["res"])
    n = len(pages) + 4
    assert all(o["ran"] == [c["state"]["_test_page"]] for c, o in zip(cases[:n], out[:n]))
    assert out[n]["res"] == "jumped" and out[n]["state"]["ask_agent"] == "replenishment"
    assert out[n + 1]["res"] == "jumped" and out[n + 1]["state"]["dash_agent"] == "margin_control"
    assert out[n + 2]["chat"] == 2                                        # starter question asked and answered
    today = out[0]["md"]
    assert "Net sales, last 28 days (ex-GST)" in today and "ri-tile" in today                  # the six tiles on top
    assert "like for like" in today and "margin target" in today                            # the story
    assert "ri-map" in today                                                                # where growth comes from
    fu = out[n + 6]
    assert fu["res"] == "jumped" and fu["state"]["ask_agent"] == "chief_of_staff"
    decisions, care, detail, margin_tile, dec_tile = out[n + 4], out[n + 5], out[n + 7], out[n + 8], out[n + 9]
    assert ":orange[Open]" in decisions["md"] and any("Purchase orders past" in b for b in decisions["buttons"])
    assert sum("→" in e for e in detail["expanders"]) >= 5                           # the agent's prepared vendor notes
    assert "Send" in detail["buttons"] and "Discard" in detail["buttons"]            # send or discard, no approve/reject
    assert "Take action" in detail["md"] and "The data" in detail["md"]
    assert margin_tile["res"] == "jumped" and margin_tile["state"]["dash_agent"] == "margin_control"
    assert dec_tile["res"] == "jumped"
    assert "Critical" in decisions["md"]
    hop = out[n + 11]
    assert hop["res"] == "jumped" and hop["state"]["dash_agent"] == "margin_control", hop["res"]
    cos_list = out[n + 10]
    assert cos_list["state"]["iss_role"] == "All roles" and any("›" not in b and len(b) > 30 for b in cos_list["buttons"])                                               # critical tag in the list
    cos = out[len(pages)]                                                               # first role page run
    assert any(b.endswith("›") for b in cos["buttons"])                                  # tiles link somewhere


def test_a_password_keeps_strangers_out(world, tmp_path):
    """With APP_PASSWORD set, a visitor without the password sees only the door: no page runs."""
    db_path = tmp_path / "gate.db"
    shutil.copy(world["db_path"], db_path)
    out = run_cases(db_path, [dict(state={"_test_page": "Today"}),
                              dict(state={"_test_page": "Today", "_gate_ok": True})], APP_PASSWORD="glow-2026")
    assert out[0]["res"] == "stopped" and out[0]["ran"] == []
    assert out[1]["res"] == "ran" and out[1]["ran"] == ["Today"]


def test_sign_in_screen_for_own_accounts(world, tmp_path):
    """With ADMIN_EMAILS and ADMIN_PASSWORD set, a new visitor sees the sign-in screen; a signed-in person gets in."""
    db_path = tmp_path / "acc.db"
    shutil.copy(world["db_path"], db_path)
    me = {"email": "boss@brand.in", "name": "", "role": "admin"}
    out = run_cases(db_path, [dict(state={"_test_page": "Today"}),
                              dict(state={"_test_page": "Agents and data", "_user": me})],
                    ADMIN_EMAILS="boss@brand.in", ADMIN_PASSWORD="Admin-pass-123")
    assert out[0]["res"] == "stopped" and out[0]["ran"] == []
    assert out[1]["res"] == "ran" and out[1]["ran"] == ["Agents and data"]


def test_a_remembered_browser_gets_straight_in(world, tmp_path):
    """'Keep me signed in': Streamlit Community Cloud strips cookies before they reach the app (the live app asked for
    the password again after a few minutes), so the browser's own storage hands the token over. A remembered browser
    goes straight in; a forgotten or revoked token shows the sign-in screen."""
    from retail_intel import db
    from retail_intel.platform import access
    db_path = tmp_path / "rem.db"
    shutil.copy(world["db_path"], db_path)
    c = db.connect(db_path)
    access.ensure(c)
    access.add_member(c, "asha@brand.in", "viewer", "Asha", by="test")
    c.execute("update members set must_change = 0 where email = 'asha@brand.in'")
    c.commit()
    tok = access.start_session(c, "asha@brand.in")
    old = access.start_session(c, "asha@brand.in")
    access.end_session(c, old)
    c.close()
    env = dict(ADMIN_EMAILS="boss@brand.in", ADMIN_PASSWORD="Admin-pass-123")
    out = run_cases(db_path, [dict(state={"_test_page": "Today", "_test_browser": {"ri_signin": tok}}),
                              dict(state={"_test_page": "Today", "_test_browser": {"ri_signin": old}}),
                              dict(state={"_test_page": "Today", "_test_browser": {}})], **env)
    assert out[0]["res"] == "ran" and out[0]["ran"] == ["Today"]
    assert out[1]["res"] == "stopped" and out[2]["res"] == "stopped"


def test_edit_tiles_swaps_one_number_for_another(world, tmp_path):
    from retail_intel import db
    from retail_intel.platform import home
    db_path = tmp_path / "tiles.db"
    shutil.copy(world["db_path"], db_path)
    out = run_cases(db_path, [dict(state={"_test_page": "Today", "tcb_net_revenue_28d": False,
                                          "tcb_aged_stock_value": True}, press=["tiles_save"])])
    assert not out[0]["res"].startswith("error"), out[0]["res"]
    tiles = home.get_tiles(db.connect(db_path), "demo (open link)")
    assert "aged_stock_value" in tiles and "net_revenue_28d" not in tiles and len(tiles) == 6


def test_closed_issue_offers_only_reopen_or_reminder(world, tmp_path):
    """After closing, the page shows the issue as closed with Reopen and Remind me only (no second Close)."""
    from retail_intel import db
    from retail_intel.platform import issues
    db_path = tmp_path / "closed.db"
    shutil.copy(world["db_path"], db_path)
    run_cases(db_path, [dict(state={"_test_page": "Issues"}, press=["sb_run"])])          # raise the routine's issues
    conn = db.connect(db_path)
    issues.close(conn, "wl:aged_stock_markdowns", "done in Shopify", "asha@brand.in")
    conn.close()
    out = run_cases(db_path, [dict(state={"_test_page": "Issues", "issue": "wl:aged_stock_markdowns"}),
                              dict(state={"_test_page": "Issues", "issue": "dispatched_not_billed:all",
                                          "iss_act_dispatched_not_billed:all": "Close"})])
    closed, open_ = out[0], out[1]
    assert closed["res"] == "ran" and "Reopen" in closed["buttons"] and "Close issue" not in closed["buttons"]
    assert "This issue is closed" in closed["md"]
    assert open_["res"] == "ran" and "Close issue" in open_["buttons"]
