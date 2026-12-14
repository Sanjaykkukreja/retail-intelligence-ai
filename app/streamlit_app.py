"""Component 5 - Interface. The owner's screen.   Run:  streamlit run app/streamlit_app.py

This file only sets things up: secrets, demo data on first start, the history store, the look, and the menu.
The pages are in views.py; the look is in style.py.

Every page is run in the automated checks against a stand-in for Streamlit, so code errors are caught; how the
pages look is only checked in a real browser. If a page shows an error, send the message back.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

# Streamlit Cloud re-runs this file after a push but keeps our other code in memory. If any of it changed on disk,
# drop the old copies so the new code is loaded (otherwise a push can break the app until a reboot).
_code_mtime = max(f.stat().st_mtime for d in (HERE.parent / "retail_intel", HERE) for f in d.rglob("*.py"))
if getattr(sys, "_ri_code_mtime", None) != _code_mtime:      # also true on the first run: harmless, nothing loaded yet
    _app = str(HERE.resolve()) + "/"                        # every module in app/ (views, style, gate, ...) and the
    for _m in [m for m, mod in list(sys.modules.items())     # retail_intel package, whatever new files are added
               if m != "__main__" and (m.split(".")[0] == "retail_intel"
                                       or str(getattr(mod, "__file__", "") or "").startswith(_app))]:
        del sys.modules[_m]
sys._ri_code_mtime = _code_mtime

import streamlit as st

for _k, _v in st.session_state.pop("_goto_state", {}).items():   # choices carried over from a jump (views.go)
    st.session_state[_k] = _v

from retail_intel import db
from retail_intel.briefing import build_briefing
from retail_intel.config import DB_PATH
from retail_intel.metrics.common import as_of
from retail_intel.platform.catalog import active_agents, load_client, load_templates
from retail_intel.platform.registry import load_plugins
from retail_intel.platform.state import StateStore, diagnose_connection, explain_connection_error

import views
from style import apply_style, sidebar_brand, top_brand

st.set_page_config(page_title="Retail Intelligence", page_icon=":material/insights:", layout="wide")
apply_style()

# Cloud hosting: keys pasted into Streamlit's "Secrets" box become environment variables.
try:
    for _k in ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_ROUTER_MODEL", "AGENT_PROVIDER", "OPENAI_API_KEY",
               "OPENAI_MODEL", "CLIENT_CONFIG_TOML", "SUPABASE_DB_URL",
               "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "DEMO_EMAIL_TO",
               "APP_PASSWORD", "APP_PASSWORD_ROLE", "ADMIN_EMAILS", "ADMIN_PASSWORD", "RI_GITHUB_TOKEN"):
        if _k in st.secrets:
            os.environ[_k] = str(st.secrets[_k])        # always take the latest value from Secrets
except Exception:  # no secrets configured (e.g. on a laptop) - fine
    pass

from retail_intel.platform.catalog import is_demo as _is_demo
from retail_intel.platform import demo_reset
_EXTENDED = False                # new days of data: the agents look at them once after start-up
_RESET_STATE = False             # the demo was rebuilt: old issues and history refer to old numbers, clear them
# First start in the cloud there is no terminal, so the app builds its own demo data (about two minutes). The demo is
# a brand of about Rs 25 Cr a year selling on its website, Amazon, Nykaa, Flipkart and quick commerce. Earlier
# website-only demo files are rebuilt once in the new size.
from retail_intel.config import SOURCE_DIR as _SRC, TRUTH_DIR as _TRUTH
if _is_demo() and not os.environ.get("RI_DB_PATH") and (
        not Path(DB_PATH).exists() or not demo_reset.is_current_scale(_SRC)):
    # Streamlit's free machines start empty after every sleep. Download the ready-built demo (seconds); build it
    # from scratch only if the download fails. One build at a time, even if several people open the app at once.
    import fcntl
    from retail_intel.config import DATA_DIR as _DATA
    Path(_DATA).mkdir(parents=True, exist_ok=True)
    with open(Path(_DATA) / ".build.lock", "w") as _lock:
        fcntl.flock(_lock, fcntl.LOCK_EX)                        # a second visitor waits here for the first build
        if not Path(DB_PATH).exists() or not demo_reset.is_current_scale(_SRC):
            with st.spinner("Waking up: loading the demo business (about 30 seconds)..."):
                _why = demo_reset.fetch_bundle(_DATA) if Path(DB_PATH).parent == Path(_DATA) else "custom path"
            if _why:
                with st.spinner("Building the demo business: a year of sales on the website, Amazon, Nykaa, "
                                "Flipkart and quick commerce. This takes a few minutes..."):
                    _r = demo_reset.rebuild_data(_SRC, _TRUTH, DB_PATH)
                if _r["status"] != "ok":
                    st.error("The data check stopped the build:\n\n" + _r["blockers"].to_string(index=False))
                    st.stop()
            _EXTENDED = _RESET_STATE = True
elif not Path(DB_PATH).exists():
    from retail_intel.config import SOURCE_DIR, TRUTH_DIR
    from retail_intel.pipeline import run_pipeline
    from retail_intel.synth.generate import generate
    with st.spinner("First start: building the data. This takes about a minute..."):
        if not (Path(SOURCE_DIR) / "billing" / "billing_invoices.csv").exists():
            generate(SOURCE_DIR, TRUTH_DIR)
        _r = run_pipeline()
    if _r["status"] != "ok":
        st.error("The data check stopped the build:\n\n" + _r["blockers"].to_string(index=False))
        st.stop()

# Demo data from before 29 Nov has no CRM tickets or purchase orders: add them once (own seed, nothing else changes).
if not (Path(_SRC) / "crm" / "crm_tickets.csv").exists() and (Path(_SRC) / "billing" / "billing_invoices.csv").exists():
    from retail_intel.pipeline import run_pipeline
    from retail_intel.config import SynthConfig
    from retail_intel.synth.ops_extras import generate_extras
    with st.spinner("Adding customer tickets and purchase orders to the demo data (about a minute)..."):
        generate_extras(_SRC, _TRUTH, SynthConfig().end.isoformat())
        run_pipeline()
# ... and no approved-offers register or last year's history (added 29 Nov, for margin control and the business review).
if not ((Path(_SRC) / "marketing" / "approved_offers.csv").exists()
        and (Path(_SRC) / "history" / "category_daily_history.csv").exists()) \
        and (Path(_SRC) / "billing" / "billing_invoices.csv").exists():
    from retail_intel.pipeline import run_pipeline
    from retail_intel.synth.commercial_extras import generate_commercial
    with st.spinner("Adding the approved-offers register and last year's sales history (about a minute)..."):
        generate_commercial(_SRC, _TRUTH)
        run_pipeline()
# ... and the demo stops on 23 Nov: add the days since (24-29 Nov) so issues can be seen changing over time.
if (Path(_SRC) / "wms" / "wms_stock_snapshots.csv").exists() and _is_demo() \
        and not os.environ.get("RI_DB_PATH"):          # never when pointed at a test copy
    from retail_intel.synth.extend_days import THROUGH, extend, last_day
    if last_day(_SRC) < THROUGH:
        from retail_intel.pipeline import run_pipeline
        with st.spinner("Adding six more days of trading to the demo (about a minute)..."):
            extend(_SRC, _TRUTH)
            _EXTENDED = True
# The files and the database must reach the same day. If they do not (a rebuild was stopped or failed), rebuild now
# and say why if it cannot, instead of quietly showing old numbers.
if (Path(_SRC) / "wms" / "wms_stock_snapshots.csv").exists() and Path(DB_PATH).exists() and not os.environ.get("RI_DB_PATH"):
    from retail_intel.metrics.common import as_of as _as_of
    from retail_intel.synth.extend_days import last_day as _last_day
    _c = db.connect(DB_PATH)
    try:
        _db_day = _as_of(_c)
    except Exception:
        _db_day = ""
    _c.close()
    if _db_day < _last_day(_SRC).isoformat():
        from retail_intel.pipeline import run_pipeline
        with st.spinner(f"Loading the new days into the database ({_db_day} to {_last_day(_SRC)})..."):
            _r = run_pipeline()
        if _r["status"] != "ok":
            st.warning("The data check stopped loading the new days, so the app still shows data to "
                       f"{_db_day}. What it found:\n\n" + _r["blockers"].to_string(index=False))
        else:
            _EXTENDED = True

conn = db.connect(DB_PATH)
load_plugins()
client = load_client()


@st.cache_resource(show_spinner="Loading saved history...")
def state_store(client_id: str, secret_fingerprint: str):
    """Once per app start, and again whenever the SUPABASE_DB_URL secret changes (the fingerprint is part of the
    cache key, so adding or fixing the secret takes effect without a reboot): connect and restore history."""
    s = StateStore.from_env(client_id)
    if s is None:
        return None, "History is not saved permanently yet."
    try:
        s.ensure()
        c = db.connect(DB_PATH)
        n = s.restore(c)
        if n.get("offers_app"):                              # markdowns approved earlier count as approved offers again
            from retail_intel.core.build_ops import build_commercial
            build_commercial(c)
        c.close()
        return s, f"History saved permanently · {sum(n.values())} records restored"
    except Exception as e:                                   # the app must still open if Supabase is down
        _u = os.environ.get("SUPABASE_DB_URL", "")
        hint = ("the string still contains [YOUR-PASSWORD]" if "YOUR-PASSWORD" in _u else
                "remove the [ ] brackets around the password" if "[" in _u or "]" in _u else explain_connection_error(e))
        return None, f"History not saved: {hint}."


import hashlib
_url = os.environ.get("SUPABASE_DB_URL", "").strip()
store, store_note = state_store(client.id, hashlib.sha256(_url.encode()).hexdigest()[:12] if _url else "")


def persist():
    """Send what changed to the history store. Called after every question and every decision."""
    if store is None:
        return
    try:
        store.save(conn)
    except Exception as e:
        st.warning(f"Not saved to the history store this time ({type(e).__name__}). It will be sent with the next change.")


# The door: nobody gets past this line without signing in (or the app password), unless it is the open demo.
from retail_intel.platform import directory as _directory
_directory.apply(conn, client)                   # real email addresses set in the app (private database)
from gate import sign_in, sign_out
from retail_intel.platform import access
user, auth_mode = sign_in(conn, client.name, persist)


@st.cache_data(show_spinner="Building today's briefing...")
def _briefing(version: str) -> dict:
    c = db.connect(DB_PATH)
    try:
        return build_briefing(c)
    finally:
        c.close()


version = conn.execute("select max(run_at) from pipeline_runs").fetchone()[0] if db.table_exists(conn, "pipeline_runs") else "0"
templates = load_templates()
agents = active_agents(client, templates)
by_id = {a.id: a for a in agents}
if st.session_state.get("dash_agent") not in by_id:
    st.session_state.dash_agent = agents[0].id
if st.session_state.get("ask_agent") not in by_id:
    st.session_state.ask_agent = client.default_agent if client.default_agent in by_id else agents[0].id

PAGES = {
    "Control tower": st.Page(views.page_control_tower, title="Today", icon=":material/space_dashboard:",
                             url_path="control-tower", default=True),
    "Ask an agent": st.Page(views.page_ask, title="Ask an agent", icon=":material/forum:", url_path="ask"),
    "Role dashboards": st.Page(views.page_roles, title="Role dashboards", icon=":material/groups:", url_path="roles"),
    "Decisions": st.Page(views.page_decisions, title="Issues", icon=":material/task_alt:", url_path="decisions"),
    "Business": st.Page(views.page_business, title="Business", icon=":material/account_balance:", url_path="business"),
    "Trends and stock": st.Page(views.page_trends, title="Trends and stock", icon=":material/monitoring:", url_path="trends"),
    "Agents and data": st.Page(views.page_setup, title="Agents and data", icon=":material/tune:", url_path="setup"),
    "Usage and history": st.Page(views.page_usage, title="Usage and history", icon=":material/history:", url_path="usage"),
}
if _RESET_STATE:                                 # rebuilt demo: start from a clean slate (people and sign-ins stay)
    try:
        demo_reset.clear_state(conn, store)
    except Exception as _e:
        st.sidebar.caption(f"Old history not cleared ({type(_e).__name__}).")
views.S.__dict__.update(conn=conn, store=store, today=as_of(conn), client=client, templates=templates, agents=agents, by_id=by_id,
                        persist=persist, briefing=lambda: _briefing(version), db_path=str(DB_PATH), pages=PAGES,
                        user=user, auth_mode=auth_mode, can=lambda perm: access.can(user, perm))

# Scheduled runs. GitHub Actions may have run the agents while this app slept: pick those runs up (checked at most
# every 2 minutes), then catch up on any scheduled time that has passed with nobody running it.
from retail_intel.platform import scheduler


@st.cache_data(ttl=120, show_spinner=False)
def _remote_last_run(_key: str):
    try:
        return store.latest("routine_runs") if store else None
    except Exception:
        return None


if store is not None:
    _remote = _remote_last_run(client.id)
    scheduler.ensure(conn)
    _local = conn.execute("select max(ts) from routine_runs").fetchone()[0]
    if _remote and (_local is None or _remote > _local):
        try:
            store.restore(conn)
            from retail_intel.core.build_ops import build_commercial
            build_commercial(conn)
        except Exception:
            pass
try:
    if _EXTENDED:                                # new days of data: let the agents look at them once now
        scheduler.run_routine(conn, client, agents, "data update", "app")
        persist()
    if scheduler.tick(conn, client, agents, source="app"):
        persist()
except Exception as _e:                          # the schedule must never stop the app opening
    st.sidebar.caption(f"Scheduled run skipped ({type(_e).__name__}).")

if store is None and _url:                      # a history store is configured but not working: help find out why
    with st.sidebar.expander("Check history connection"):
        if st.button("Run the check", key="diag_conn"):
            for ok, line in diagnose_connection(_url):
                st.markdown((":green[OK] " if ok else ":red[Problem] ") + line)
            try:
                StateStore(_url, client.id).ensure()
                st.success("Connected. Reboot the app (Manage app, then Reboot) to start saving history.")
            except Exception as e:
                st.error(f"Database said: {explain_connection_error(e)}")
                detail = str(e)
                for secret in {_url, _url.split("@")[0]}:
                    detail = detail.replace(secret, "***")
                st.caption(detail[:300])
sidebar_brand(client.name, f"Data through {views.S.today} · {len(agents)} agents  \n{store_note}",
              str(HERE / "logo.svg"), str(HERE / "logo_icon.svg"))
top_brand(client.name, f"{user.get('name') or user['email']} · {user['role']}")
views.sidebar_agents()
if auth_mode == "open":
    st.sidebar.warning("Open demo: anyone with the link can approve. Set APP_PASSWORD or Google sign-in in Secrets.")
elif auth_mode == "sso":
    st.sidebar.button("Sign out", on_click=st.logout, key="signout")
elif auth_mode == "accounts":
    st.sidebar.button("Sign out", on_click=sign_out, args=(conn, persist), key="signout")
nav = st.navigation({
    "Overview": [PAGES["Control tower"], PAGES["Ask an agent"]],
    "Work": [PAGES["Role dashboards"], PAGES["Decisions"], PAGES["Business"], PAGES["Trends and stock"]],
    "Admin": [PAGES["Agents and data"], PAGES["Usage and history"]],
})
nav.run()
