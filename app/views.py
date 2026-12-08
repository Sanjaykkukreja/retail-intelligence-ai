"""The seven pages. Shared objects (database connection, client, agents, history store) are set by the main app in S.

Overview   Control tower | Ask an agent
Work       Role dashboards | Decisions | Trends and stock
Admin      Agents and data | Usage and history
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pandas as pd
import streamlit as st

from retail_intel import db
from retail_intel.actions import check_outcomes, decide, list_recommendations, mark_done
from retail_intel.agent.models import make_model
from retail_intel.agent.orchestrator import Agent
from retail_intel.agent.tools import Toolbox
from retail_intel.findings import answer_question
from retail_intel.metrics import funnel_fulfilment as ff
from retail_intel.metrics import inventory, sales
from retail_intel.metrics.common import context, shift
from retail_intel.platform.catalog import available_streams, load_streams, readiness, validate
from retail_intel.platform.dashboards import agent_dashboard, control_tower, fmt_value, recommendations_by_agent
from retail_intel.platform.definitions import RULES, change_rule, register, sign_off
from retail_intel.platform.questions import family_summary, load_families, promotions, question_log, request_promotion
from retail_intel.platform import action_engine as ae
from retail_intel.platform import cases
from retail_intel.platform.playbooks import run_playbooks
from retail_intel.platform.registry import ACTIONS, CONNECTORS

from style import CHART, card_title, page_header, pills, severity_label

class _RunState(threading.local):
    """What one page run needs: conn, today, client, templates, agents, by_id, persist, briefing, db_path, pages, user.
    Streamlit runs each visitor's page in its own thread, so this is kept per thread: two people (or two tabs) on the
    app at once must never share a database connection or a signed-in user."""


S = _RunState()


# ------------------------------------------------------------------------------------------------ shared pieces
def go(page: str, **state):
    """Jump to another page, optionally choosing an agent or filter there. The choices are applied at the start of
    the next run (streamlit_app.py), before any widget is drawn: setting a widget's value after it is on screen
    (e.g. the agent picker on a role page) is not allowed by Streamlit."""
    st.session_state["_goto_state"] = {**st.session_state.get("_goto_state", {}), **state}
    st.switch_page(S.pages[page])


def kpi(col, k, help_text=None):
    col.metric(k["label"], k["text"], help=help_text or k.get("error") or None)


def who() -> str:
    """The signed-in person, for the audit trail."""
    return S.user["email"] if getattr(S, "user", None) else "owner"


def allowed(perm: str) -> bool:
    return S.can(perm) if hasattr(S, "can") else True


def agent_name(agent_id) -> str:
    return S.by_id[agent_id].name if agent_id in S.by_id else "-"


def rec_list(recs: pd.DataFrame, key_prefix: str, empty: str = "Nothing waiting. You are up to date."):
    """Recommendations with approve / reject / done."""
    if recs.empty:
        st.caption(empty)
    for _, r in recs.iterrows():
        impact = f" · about {fmt_value(r['est_impact_inr'], 'inr')}" if pd.notna(r["est_impact_inr"]) else ""
        owner = f" · {agent_name(r['agent'])}" if "agent" in r and r.get("agent") in S.by_id else ""
        with st.expander(f"{severity_label(r['severity'])}  {r['title']}{impact}{owner}"):
            st.markdown(f"**Suggested action:** {r['action']}")
            if r.get("decision_note"):
                st.markdown(f"**Your note:** {r['decision_note']}")
            if r.get("outcome_note"):
                st.info(f"Outcome: {r['outcome_note']}")
            note = st.text_input("Note (optional)", key=f"{key_prefix}n{r['id']}", placeholder="e.g. PO raised with supplier")
            c1, c2, c3, _ = st.columns([1, 1, 1, 3])
            ok = not allowed("approve")
            if r["status"] == "proposed" and c1.button("Approve", key=f"{key_prefix}a{r['id']}", type="primary", disabled=ok):
                decide(S.conn, int(r["id"]), True, note, by=who()); S.persist(); st.rerun()
            if r["status"] == "proposed" and c2.button("Reject", key=f"{key_prefix}r{r['id']}", disabled=ok):
                decide(S.conn, int(r["id"]), False, note, by=who()); S.persist(); st.rerun()
            if r["status"] == "approved" and c3.button("Mark done", key=f"{key_prefix}d{r['id']}", disabled=ok):
                mark_done(S.conn, int(r["id"]), note); S.persist(); st.rerun()
            st.caption(f"#{r['id']} · {r['status']}")


def action_list(acts: pd.DataFrame, key_prefix: str, empty: str = "Nothing waiting for approval."):
    """Actions an agent prepared: read exactly what would be sent, then approve or reject."""
    if acts.empty:
        st.caption(empty)
    for _, a in acts.iterrows():
        label = ACTIONS.get(a["type"]).label if a["type"] in ACTIONS else a["type"]
        badge = {"proposed": ":orange[Waiting]", "sent": ":green[Sent]", "failed": ":red[Failed]",
                 "rejected": ":gray[Rejected]"}.get(a["status"], a["status"])
        with st.expander(f"{badge}  {a['subject']}  ·  {agent_name(a['agent'])}"):
            st.markdown(f"**{label}** to **{a['to_name']}** ({a['to_email']})"
                        + (f" · linked to case #{int(a['case_id'])}" if pd.notna(a.get("case_id")) and a.get("case_id") else ""))
            st.text_area("Message", a["body"], height=220, disabled=True, key=f"{key_prefix}b{a['id']}",
                         label_visibility="collapsed")
            if a.get("attachment_csv"):
                att = pd.read_csv(pd.io.common.StringIO(a["attachment_csv"]))
                st.caption(f"Attachment: {a['attachment_name']} ({len(att)} rows)")
                table(att.head(15))
                st.download_button("Download attachment", a["attachment_csv"], file_name=a["attachment_name"],
                                   mime="text/csv", key=f"{key_prefix}dl{a['id']}")
            if a["status"] == "proposed":
                note = st.text_input("Note (optional)", key=f"{key_prefix}n{a['id']}")
                c1, c2, _ = st.columns([1.3, 1, 3])
                if c1.button("Approve and send", key=f"{key_prefix}ok{a['id']}", type="primary", disabled=not allowed("approve")):
                    ae.approve(S.conn, int(a["id"]), who(), note); S.persist(); st.rerun()
                if c2.button("Reject", key=f"{key_prefix}no{a['id']}", disabled=not allowed("approve")):
                    ae.reject(S.conn, int(a["id"]), who(), note); S.persist(); st.rerun()
            else:
                st.caption(f"{a['status']} · {a.get('delivery') or ''} {a.get('result') or ''}".strip())


def case_list(cs: pd.DataFrame, key_prefix: str, empty: str = "No hand-overs yet."):
    if cs.empty:
        st.caption(empty)
    for _, c in cs.iterrows():
        badge = {"open": ":orange[Open]", "accepted": ":blue[Accepted]", "done": ":green[Done]",
                 "returned": ":gray[Returned]"}.get(c["status"], c["status"])
        with st.expander(f"{badge}  {agent_name(c['from_agent'])} → {agent_name(c['to_agent'])}:  {c['title']}"):
            if c["summary"]:
                st.markdown(c["summary"])
            st.markdown(f"**Asked:** {c['requested']}")
            for _, e in cases.history(S.conn, int(c["id"])).iterrows():
                st.caption(f"{e['ts'][:16].replace('T', ' ')} · {agent_name(e['actor']) if e['actor'] in S.by_id else e['actor']}"
                           f" · {e['event']}: {e['note']}")
            rows = pd.read_json(pd.io.common.StringIO(c["items_json"])) if c["items_json"] not in (None, "", "[]") else pd.DataFrame()
            if len(rows):
                st.caption(f"{int(c['items'])} items")
                table(rows.head(10))
            if c["status"] in ("open", "accepted") and st.button("Mark done", key=f"{key_prefix}cd{c['id']}",
                                                                 disabled=not allowed("approve")):
                cases.update(S.conn, int(c["id"]), "done", who(), "closed by the owner"); S.persist(); st.rerun()


def team_feed(limit: int = 8):
    """Who handed what to whom, and what came of it."""
    ev = cases.history(S.conn, limit=limit)
    if ev.empty:
        st.caption("No hand-overs between agents yet. Run the agent routines to see the team at work.")
        return
    titles = cases.list_cases(S.conn).set_index("id")["title"].to_dict()
    for _, e in ev.iterrows():
        who = agent_name(e["actor"]) if e["actor"] in S.by_id else e["actor"]
        st.markdown(f"**{who}** {e['event']} · case #{e['case_id']}: {titles.get(e['case_id'], '')}  \n"
                    f"<span style='color:#6B6A65;font-size:0.85rem'>{e['ts'][:16].replace('T', ' ')} · {e['note']}</span>",
                    unsafe_allow_html=True)


def sidebar_agents():
    """Always visible: when the agents last ran, when they run next, and a button to run them now."""
    from datetime import datetime, timezone

    from retail_intel.platform import scheduler as sc
    try:
        sched = sc.get(S.conn, S.client)
        last = sc.runs(S.conn, 1)
        nxt = sc.next_slot(sched, datetime.now(timezone.utc)) if sched["enabled"] else None
        when = ""
        if len(last):
            t = datetime.fromisoformat(last.iloc[0]["ts"]).astimezone(nxt.tzinfo if nxt else timezone.utc)
            when = f"Last run {t.strftime('%d %b %H:%M')} ({int(last.iloc[0]['new_items'])} new)"
        st.sidebar.caption("  \n".join(x for x in [when, f"Next {nxt.strftime('%a %H:%M')}" if nxt else "Schedule off"] if x))
    except Exception:
        pass
    if st.sidebar.button("Run agents now", icon=":material/play_arrow:", key="sb_run", type="primary",
                         disabled=not allowed("run_routines"), width="stretch"):
        new = run_routines()
        st.session_state["_run_note"] = (f"The agents found {len(new)} new items: see Issues." if len(new)
                                         else "The agents ran: nothing new since the last run.")
        st.rerun()
    if st.session_state.get("_run_note"):
        st.sidebar.success(st.session_state.pop("_run_note"))


def run_routines():
    from retail_intel.platform import scheduler
    log = scheduler.run_routine(S.conn, S.client, S.agents, "manual", "app")["log"]
    S.persist()
    return log[log["new"]] if len(log) else log


PRETTY = {"sales_28d": "Sales, 28 days (Rs)", "yoy_pct": "vs last year %", "like_for_like_pct": "Like for like %",
          "margin_vs_target_pp": "Margin vs target (pts)", "est_impact_inr": "Impact (Rs)", "mom_per_day_pct": "Month on month %",
          "margin_last_year_pct": "Margin last year %"}


def pretty_name(c: str) -> str:
    """Column names people read: words, units at the end."""
    if c in PRETTY:
        return PRETTY[c]
    n = str(c)
    unit = " (Rs)" if n.endswith("_inr") else " %" if n.endswith("_pct") else " (pts)" if n.endswith("_pp") else ""
    for suf in ("_inr", "_pct", "_pp"):
        if n.endswith(suf):
            n = n[: -len(suf)]
    n = n.replace("_28d", " 28 days").replace("yoy", "vs last year").replace("sku", "SKU").replace("_", " ").strip()
    return (n[:1].upper() + n[1:] + unit) if n else str(c)


def table(df: pd.DataFrame, **kw):
    if isinstance(df, pd.DataFrame) and len(df.columns):
        df = df.rename(columns={c: pretty_name(c) for c in df.columns})
    st.dataframe(df, hide_index=True, **kw)          # tables stretch to the page width by default


# ------------------------------------------------------------------------------------------------ Overview
HOME_CSS = """<style>
.ri-tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;margin:4px 0 8px}
.ri-tile{background:#FFFFFF;border:1px solid #E6E4DE;border-radius:14px;padding:14px 16px;display:flex;flex-direction:column;gap:4px}
.ri-tile .l{font-size:.78rem;color:#6B6A65;line-height:1.3}
.ri-tile .v{font-size:1.45rem;font-weight:600;color:#1A1A18}
.ri-tile .n{font-size:.76rem;color:#6B6A65}
.ri-tile .n.good{color:#1F7A4D;font-weight:600}.ri-tile .n.bad{color:#B42318;font-weight:600}
.ri-tile{height:100%;box-sizing:border-box}
.ri-tile.ri-bare{background:transparent;border:none;padding:0}
[class*="st-key-ri_tiles"] [data-testid="stHorizontalBlock"]{flex-wrap:wrap !important;gap:12px !important}
[class*="st-key-ri_tiles"] [data-testid="stColumn"]{flex:1 1 calc(33.3% - 12px) !important;min-width:calc(33.3% - 12px) !important;width:auto !important}
@media (max-width:640px){[class*="st-key-ri_tiles"] [data-testid="stColumn"]{min-width:calc(50% - 8px) !important;flex-basis:calc(50% - 8px) !important}}
.st-key-ri_tiles [data-testid="stHorizontalBlock"]{flex-wrap:wrap !important;gap:12px !important}
.st-key-ri_tiles [data-testid="stColumn"]{flex:1 1 calc(33.3% - 12px) !important;min-width:calc(33.3% - 12px) !important;width:auto !important}
@media (max-width:640px){.st-key-ri_tiles [data-testid="stColumn"]{min-width:calc(50% - 8px) !important;flex-basis:calc(50% - 8px) !important}}
[class*="st-key-tile_"] .stButton button{padding:0;min-height:0;color:#C2410C;font-weight:600}
[class*="st-key-tile_"] .stButton{margin-top:-6px}
.ri-story{font-size:1.3rem;line-height:1.5;font-weight:500;color:#1A1A18;margin:2px 0 6px}
.ri-story .good{color:#1F7A4D;font-weight:700}.ri-story .bad{color:#B42318;font-weight:700}
.ri-story .accent{color:#C2410C;font-weight:700}
.ri-label{font-size:.75rem;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:#6B6A65;margin-top:6px}
.ri-bar{position:relative;height:10px;border-radius:999px;background:#EFEDE8;margin:10px 0 6px}
.ri-bar .f{position:absolute;left:0;top:0;height:10px;border-radius:999px;background:#1A1A18}
.ri-bar .t{position:absolute;top:-5px;width:2px;height:20px;background:#C2410C}
.ri-map{position:relative;width:100%;max-width:560px;height:260px;margin:4px 0}
.ri-map .ax{position:absolute;background:#D6D1C8}
.ri-map .q{position:absolute;font-size:.7rem;color:#6B6A65}
.ri-map .b{position:absolute;border-radius:50%;transform:translate(-50%,-50%);opacity:.85}
.ri-map .bl{position:absolute;z-index:2;font-size:.75rem;font-weight:600;white-space:nowrap;transform:translate(0,-50%);text-shadow:0 0 3px #fff,0 0 3px #fff,0 0 3px #fff}
</style>"""


@st.cache_data(show_spinner="Reading the business...", max_entries=4)
def _review(today: str, data_key: str):
    """Year-on-year review and category scorecard: heavy, so worked out once per data day."""
    from retail_intel.metrics import business_review as br
    try:
        return br.business_review(S.conn, S.client)
    except Exception:
        return {}


def tile_grid(ts: list[dict], prefix: str):
    """Number tiles, two to a row on a phone, each with a link to where the number comes from."""
    st.markdown(HOME_CSS, unsafe_allow_html=True)
    with st.container(key=f"ri_tiles_{prefix}" if prefix != "tile_go_" else "ri_tiles"):
        cols = st.columns(len(ts) or 1)
        for col, t in zip(cols, ts):
            with col.container(border=True, key=f"tile_{prefix}{t['name']}"):
                st.markdown(_tile_html(t, boxed=False), unsafe_allow_html=True)
                if t.get("page") and st.button(f"{t.get('link', 'Open')} ›", key=f"{prefix}{t['name']}", type="tertiary"):
                    if t["page"] == "Decisions":
                        st.session_state.pop("issue", None)
                    go(t["page"], **t["state"])


def _tile_html(t, boxed: bool = True) -> str:
    from style import esc
    cls = "ri-tile" if boxed else "ri-tile ri-bare"
    return (f'<div class="{cls}"><span class="l">{esc(t["label"])}</span><span class="v">{esc(t["text"])}</span>'
            f'<span class="n {t["tone"]}">{esc(t["note"])}</span></div>')


def _tiles_html(ts):
    from style import esc
    cells = "".join(f'<div class="ri-tile"><span class="l">{esc(t["label"])}</span><span class="v">{esc(t["text"])}</span>'
                    f'<span class="n {t["tone"]}">{esc(t["note"])}</span></div>' for t in ts)
    return f'<div class="ri-tiles">{cells}</div>'


def _story_html(segments):
    from style import esc
    return '<p class="ri-story">' + "".join(f'<span class="{tone}">{esc(t)}</span>' if tone else esc(t)
                                           for t, tone in segments) + "</p>"


def _growth_map_html(g: pd.DataFrame) -> str:
    """Categories on growth (x, like for like) vs margin against target (y); bubble area = sales."""
    from style import esc
    if g.empty or g["like_for_like_pct"].isna().all():
        return ""
    g = g.dropna(subset=["like_for_like_pct", "margin_vs_target_pp"])
    x0, x1 = min(-10.0, g["like_for_like_pct"].min() - 5), max(10.0, g["like_for_like_pct"].max() + 5)
    y0, y1 = min(-5.0, g["margin_vs_target_pp"].min() - 2), max(5.0, g["margin_vs_target_pp"].max() + 2)
    X = lambda v: 4 + 84 * (v - x0) / (x1 - x0)                 # percent of width, room for labels on the right
    Y = lambda v: 8 + 84 * (y1 - v) / (y1 - y0)                 # percent of height
    top = g["sales_28d"].max() or 1
    out = [f'<div class="ri-map" role="img" aria-label="Categories by growth and margin">',
           f'<div class="ax" style="left:{X(0):.1f}%;top:0;width:1px;height:100%"></div>',
           f'<div class="ax" style="left:0;top:{Y(0):.1f}%;width:100%;height:1px"></div>',
           '<span class="q" style="left:2px;top:2px">Shrinking</span>',
           '<span class="q" style="right:2px;top:2px;color:#1F7A4D;font-weight:600">Growing, healthy</span>',
           '<span class="q" style="left:2px;bottom:2px;color:#B42318;font-weight:600">Shrinking, margin thin</span>',
           '<span class="q" style="right:2px;bottom:2px;color:#9A3412;font-weight:600">Growing, margin thin</span>',
           f'<span class="q" style="left:2px;top:calc({Y(0):.1f}% - 16px)">margin target</span>']
    for _, r in g.iterrows():
        d = 14 + 34 * (float(r["sales_28d"]) / top) ** 0.5
        col = {"growing": "#1A1A18", "declining": "#B42318"}.get(r["verdict"], "#8A8983")
        if r["margin_vs_target_pp"] < -5 and r["verdict"] == "growing":
            col = "#C2410C"
        x, y = X(r["like_for_like_pct"]), Y(r["margin_vs_target_pp"])
        out.append(f'<div class="b" style="left:{x:.1f}%;top:{y:.1f}%;width:{d:.0f}px;height:{d:.0f}px;background:{col}"></div>')
        lx = f"left:calc({x:.1f}% + {d / 2 + 4:.0f}px)" if x < 70 else f"right:calc({100 - x:.1f}% + {d / 2 + 4:.0f}px)"
        out.append(f'<span class="bl" style="{lx};top:{y:.1f}%;color:{col}">{esc(r["category"])} '
                   f'{r["like_for_like_pct"]:+.0f}%</span>')
    return "".join(out) + "</div>"


def _edit_tiles():
    """Tick up to six numbers, grouped by the role that owns them. Untick one to make room for another."""
    from retail_intel.platform import home
    choices = home.tile_choices()
    current = home.get_tiles(S.conn, who())
    groups: dict[str, list[str]] = {}
    for name in choices:
        groups.setdefault(home.tile_owner(name, S.agents) or "Company", []).append(name)
    with st.popover("Edit tiles", icon=":material/tune:"):
        picked = [n for n in choices if st.session_state.get(f"tcb_{n}", n in current)]
        st.caption(f"**{len(picked)} of {home.MAX_TILES} chosen.** Untick one to make room for another. A removed tile "
                   "only leaves this page: the agents still raise the problem under Needs you.")
        for owner, names in sorted(groups.items(), key=lambda kv: (kv[0] != "Chief of staff", kv[0])):
            st.markdown(f"**{owner}**")
            for n in names:
                on = st.session_state.get(f"tcb_{n}", n in current)
                st.checkbox(choices[n], value=n in current, key=f"tcb_{n}",
                            disabled=(not on) and len(picked) >= home.MAX_TILES)
        c1, c2 = st.columns(2)
        if c1.button("Save", type="primary", key="tiles_save"):
            ticked = lambda n: st.session_state.get(f"tcb_{n}", n in current)
            chosen = [n for n in current if ticked(n)] + [n for n in choices if ticked(n) and n not in current]
            home.set_tiles(S.conn, chosen, who()); S.persist(); st.rerun()
        if c2.button("Reset to default", key="tiles_reset"):
            home.set_tiles(S.conn, None, who()); S.persist()
            for n in choices:
                st.session_state.pop(f"tcb_{n}", None)
            st.rerun()


def page_control_tower():
    from retail_intel.platform import home
    from style import esc
    st.markdown(HOME_CSS, unsafe_allow_html=True)
    page_header("Today", f"Data through {S.today}.", eyebrow=S.client.name)

    data_health_banner("today")

    # 1. the owner's numbers
    head_l, head_r = st.columns([3, 1.2])
    head_l.markdown('<div class="ri-label">Your numbers</div>', unsafe_allow_html=True)
    with head_r:
        _edit_tiles()
    tile_grid(home.tiles(S.conn, S.agents, who()), "tile_go_")

    # 2. the story
    rev = _review(S.today, str(db.read(S.conn, "select count(*) n from fact_offers").iloc[0, 0])
                  if db.table_exists(S.conn, "fact_offers") else "0")
    stry = home.story(S.conn, S.client, S.agents, rev)
    st.markdown('<div class="ri-label">The story today · Chief of staff</div>', unsafe_allow_html=True)
    st.markdown(_story_html(stry["segments"]), unsafe_allow_html=True)
    fcols = st.columns(len(stry["follow_ups"]) or 1)
    for col, (q, agent) in zip(fcols, stry["follow_ups"]):
        if col.button(q, key=f"fu_{q}", width="stretch"):
            go("Ask an agent", ask_agent=agent if agent in S.by_id else S.client.default_agent, ask_prefill=q)

    # 3. decide this week: open issues as ranked decisions with their profit and cash effect; then reminders due
    from retail_intel.platform import decide, issues
    allis = issues.list_issues(S.conn, S.agents)
    st.subheader("Decide this week")
    dw = decide.this_week(S.conn, S.agents, 0)
    if dw.empty:
        st.caption("Nothing needs a decision. You are up to date.")
    else:
        sized = dw.dropna(subset=["profit"])
        st.caption(f"{len(dw)} open decisions, biggest profit first. Effect over the next 30 days if you act now: "
                   f"about {home.fmt_inr(float(sized['profit'].clip(lower=0).sum()))} of profit across the list. "
                   "Cash below zero means the decision uses cash (stock to buy).")
        for _, r in dw.head(5).iterrows():
            with st.container(border=True):
                tag = ":red-background[**Critical**] " if r["critical"] else ""
                prof = (f":green[**+{fmt_value(r['profit'], 'inr')} profit**]" if r["profit"] and r["profit"] > 0
                        else "profit about neutral" if r["profit"] == 0 else "not sized")
                cash = ("" if r["cash"] is None or pd.isna(r["cash"]) or r["cash"] == 0 else
                        f" · :green[+{fmt_value(r['cash'], 'inr')} cash]" if r["cash"] > 0
                        else f" · :orange[{fmt_value(r['cash'], 'inr')} cash]")
                st.markdown(f"{tag}**{int(r['rank'])}** · {r['owner_name']} · {prof}{cash}")
                if st.button(r["decision"], key=f"dw_{r['key']}", type="tertiary", icon=":material/chevron_right:"):
                    open_issue(r["key"])
                st.caption(f"{r['title']}  \nHow it is sized: {r['how']}")
        if len(dw) > 5 and st.button(f"See all {len(dw)} decisions", key="ny_all"):
            st.session_state.pop("issue", None)
            go("Decisions", iss_view="Open", iss_role="All roles")
    due = allis[allis["reminder_due"].astype(bool)] if len(allis) else allis
    if len(due):
        st.markdown(f"**Reminders due ({len(due)})**")
        issue_rows(due, "ny_", limit=4)

    # 4. looking ahead
    ah = home.ahead(S.conn, S.client, rev)
    st.subheader("Looking ahead")
    mm = ah["month_margin"] or {}
    if mm.get("projected_month_margin_pct") is not None:
        with st.container(border=True):
            proj, tgt = mm["projected_month_margin_pct"], mm["margin_target_pct"]
            scale = max(proj, tgt) * 1.15
            colr = "#1F7A4D" if mm["on_track"] else "#B42318"
            st.markdown(f'<div style="display:flex;justify-content:space-between;align-items:baseline">'
                        f'<b>{esc(mm["month"])} margin, projected</b><span style="font-size:1.3rem;font-weight:700;color:{colr}">'
                        f'{proj:.1f}%</span></div><div class="ri-bar"><div class="f" style="width:{100 * proj / scale:.0f}%">'
                        f'</div><div class="t" style="left:{100 * tgt / scale:.0f}%"></div></div>'
                        f'<div style="display:flex;justify-content:space-between;font-size:.78rem;color:#6B6A65">'
                        f'<span>{mm["mtd_margin_pct"]:.1f}% so far · {mm["days_left"]} days left</span><span>Target {tgt:.0f}%</span></div>',
                        unsafe_allow_html=True)
            if not mm["on_track"]:
                st.caption(mm["levers"][0])
    c1, c2 = st.columns(2)
    with c1.container(border=True):
        st.markdown("**Runs out before new stock could land**")
        r = ah["runs_out"]
        if len(r):
            for _, x in r.iterrows():
                st.markdown(f"{esc(x['name'])}  \n<span style='color:#6B6A65;font-size:.82rem'>runs out {x['runs_out_on']}"
                            f" · stock lands {x['arrives_if_ordered_today']} if ordered today</span>", unsafe_allow_html=True)
        else:
            st.caption("Nothing at risk.")
    with c2.container(border=True):
        st.markdown("**Late vendors and aged stock**")
        lp = ah["late_pos"]
        if len(lp):
            oos = lp[lp["out_of_stock_now"].astype(bool)]
            st.markdown(f"{len(lp)} purchase orders late, up to {int(lp['days_late'].max())} days"
                        + (f"; **{esc(oos.iloc[0]['name'])}** is out of stock until {esc(oos.iloc[0]['vendor_name'])} delivers."
                           if len(oos) else "."))
        if ah["aged_skus"]:
            st.markdown(f"{home.fmt_inr(ah['aged_value'])} of aged stock at cost on {ah['aged_skus']} SKUs, "
                        f"mostly {esc(ah['aged_top_category'])}. Markdowns are prepared for your approval.")

    # 5. where growth comes from
    g = home.growth_map(rev)
    if len(g):
        st.subheader("Where growth comes from")
        st.caption("Last 28 days vs the same days last year, normal days only. Up = margin above target. Bubble = sales.")
        with st.container(border=True):
            st.markdown(_growth_map_html(g), unsafe_allow_html=True)
            pick = st.selectbox("Category health", list(g["category"]), key="gm_cat")
            row = g[g["category"] == pick].iloc[0]
            m1, m2, m3 = st.columns(3)
            m1.metric("Like-for-like growth", f"{row['like_for_like_pct']:+.1f}%")
            m2.metric("Margin", f"{row['margin_pct']:.1f}%", f"{row['margin_vs_target_pp']:+.1f} pts vs target")
            m3.metric("Days of cover", f"{row['days_of_cover']:.0f}" if pd.notna(row["days_of_cover"]) else "-")
            st.caption(f"Challenges: {row['challenges']}")

    # 5b. what we decided recently, and what it should do
    from retail_intel.platform import ledger
    try:
        sm = ledger.summary(S.conn, 7)
        if sm["approved"] or sm["due_next_7_days"]:
            st.subheader("Last 7 days")
            with st.container(border=True):
                st.markdown(f"You approved **{sm['approved']} decisions**, expected to be worth about "
                            f"**{fmt_value(sm['expected_inr'], 'inr')}**. {sm['due_next_7_days']} results can be judged "
                            f"in the next 7 days" + (f"; {sm['improved']} of {sm['judged']} judged so far improved." if sm["judged"] else "."))
                if st.button("See what we decided", key="ld_go"):
                    go("Decisions")
    except Exception:
        pass

    # 6. the team at work
    st.subheader("The team at work")
    with st.container(border=True):
        st.caption(f"{len(cases.list_cases(S.conn, status='open'))} open hand-overs between agents · "
                   "run the agents any time from the side bar")
        team_feed(5)

    # 7. the agents and the written briefing, out of the way
    ct = control_tower(S.conn, S.agents)
    with st.expander("The agents"):
        for _, a in ct["agents"].iterrows():
            c1, c2, c3 = st.columns([3, 1, 1])
            c1.markdown(f"**{esc(a['agent'])}** · {esc(a['role'])}  \n<span style='color:#6B6A65;font-size:.82rem'>"
                        f"{esc(a['north_star'])}: {esc(a['north_star_value'])} · {int(a['decisions_waiting'])} waiting</span>",
                        unsafe_allow_html=True)
            if c2.button("Dashboard", key=f"ct_d_{a['agent_id']}"):
                go("Role dashboards", dash_agent=a["agent_id"])
            if c3.button("Ask", key=f"ct_a_{a['agent_id']}", type="primary"):
                go("Ask an agent", ask_agent=a["agent_id"])
    with st.expander("Written briefing"):
        st.markdown(S.briefing()["markdown"])
    st.caption(f"AI spend so far: ${ct['ai_cost_usd']:.2f}. This page costs nothing: it is built from the checks, "
               "not written by the AI. Only questions to an agent call the AI.")


def page_ask():
    by_id = S.by_id
    t = by_id[st.session_state.ask_agent]
    if st.session_state.get("chat_agent") != t.id:                     # each agent keeps its own conversation
        st.session_state.chat, st.session_state.session_id, st.session_state.chat_agent = [], None, t.id
    left, mid, right = st.columns([1, 4, 1])
    with mid:
        st.selectbox("Talk to", list(by_id), key="ask_agent", label_visibility="collapsed",
                     format_func=lambda x: f"{by_id[x].name} · {by_id[x].role}")
        if make_model("answer") is None:
            st.info("No Claude API key found, so answers show the evidence the agent gathered instead of a written reply.")
        q = None
        if not st.session_state.chat:
            st.markdown(f'<div class="ri-chat-empty"><div class="ri-eyebrow">{t.role}</div>'
                        f'<div class="ri-hero">What would you like to know?</div>'
                        f'<div class="ri-sub" style="margin:0 auto">{t.goal}</div></div>', unsafe_allow_html=True)
            for sq in t.starter_questions:
                if st.button(sq, key=f"sq_{t.id}_{sq}", width="stretch"):
                    q = sq
        for role, text in st.session_state.chat:
            with st.chat_message(role, avatar=":material/person:" if role == "user" else ":material/insights:"):
                st.markdown(text)
        if not allowed("ask"):
            st.info("Your role can read answers but not ask new questions. Ask your admin for the manager role.")
            return
        st.caption("Agents can miss things. If an answer is wrong or incomplete, just say so in your reply "
                   "(\"did you check the open PO?\"): the agent checks again, and every agent remembers the lesson.")
        typed = st.chat_input(f"Ask the {t.name}...")
        q = typed or q or st.session_state.pop("ask_prefill", None)
        if q:
            st.session_state.chat.append(("user", q))
            with st.chat_message("user", avatar=":material/person:"):
                st.markdown(q)
            with st.chat_message("assistant", avatar=":material/insights:"):
                with st.spinner("Checking the data..."):
                    try:
                        r = Agent.from_env(S.db_path, template=t).ask(q, st.session_state.session_id)
                    except Exception as e:                    # never crash the page on a failed AI call
                        from retail_intel.agent.models import explain_ai_error
                        st.session_state.chat.pop()           # the question was not answered: do not keep it
                        st.error(explain_ai_error(e))
                        return
                st.session_state.session_id = r.session_id
                S.persist()
                st.markdown(r.answer)
                cost = f" · ${r.cost_usd:.3f}" if r.cost_usd is not None else ""
                tag = "Exploratory" if r.exploratory else "Certified tools"
                st.caption(f"{tag} · {len(r.tools_used)} checks{cost} · {r.latency_s}s")
                with st.popover("How this was answered"):
                    st.markdown(f"**Agent:** {t.name}  \n**Question type:** {r.intent} ({r.pattern})  \n"
                                f"**Checks run:** {', '.join(r.tools_used) or 'none'}  \n"
                                f"**Tokens:** {r.usage.total_input_tokens + r.usage.output_tokens:,} "
                                f"({r.usage.cache_read_tokens:,} from cache)")
                if r.grounded is False:
                    st.warning("Some figures could not be traced to the data. Check them before acting.")
                team_bits = ([f"consulted {', '.join(agent_name(a) for a in r.consulted)}"] if r.consulted else []) + \
                            ([f"handed over case #{', #'.join(map(str, r.handoffs))}"] if r.handoffs else []) + \
                            ([f"prepared {len(r.actions_proposed)} action(s): send or discard them on the issue (Issues)"]
                             if r.actions_proposed else [])
                if team_bits:
                    st.info("Team work: " + "; ".join(team_bits) + ".")
                _show_lessons(r.lessons)
            st.session_state.chat.append(("assistant", r.answer))
        if st.session_state.chat and st.button("New conversation", icon=":material/add:"):
            st.session_state.chat, st.session_state.session_id = [], None
            st.rerun()


# ------------------------------------------------------------------------------------------------ Work
def page_roles():
    by_id = S.by_id
    t = by_id[st.selectbox("Agent", list(by_id), key="dash_agent", format_func=lambda x: by_id[x].name)]
    d = agent_dashboard(S.conn, t, S.agents, Toolbox(S.db_path))
    page_header(t.name, t.goal, eyebrow=t.role)
    pills((t.autonomy_label, ""), (t.cadence, ""))
    from retail_intel.platform import home
    ks = ([dict(d["north_star"], _note="North star")] if d["north_star"] else []) + \
         [dict(k, _note="Guardrail") for k in d["guardrails"]] + [dict(k, _note="") for k in d["kpis"]]
    seen, ts = set(), []
    for k in ks:
        if k["name"] in seen:
            continue
        seen.add(k["name"])
        page, state, link = home.tile_target(k["name"], S.agents, here=t.id, label=k["label"])
        ts.append(dict(name=k["name"], label=k["label"], text=k["text"], note=k["_note"], tone="", page=page,
                       state=state, link=link))
    tile_grid(ts, f"rt_{t.id}_")
    from retail_intel.platform import issues
    allis = issues.list_issues(S.conn, S.agents)
    oversees = "*" in t.finding_types
    mine = allis if oversees or allis.empty else allis[allis["owner"] == t.id]
    open_mine = mine[mine["status"] == "open"] if len(mine) else mine
    acted = mine[mine["status"] == "actioned"] if len(mine) else mine
    tab_iss, tab_data, tab_about = st.tabs([f"Open issues ({len(open_mine)})", "Details", "How it is judged"])
    with tab_iss:
        due = int(acted["reminder_due"].astype(bool).sum()) if len(acted) else 0
        st.caption(f"{len(open_mine)} open · {len(acted)} actioned" + (f" ({due} reminder due)" if due else "")
                   + (" · the Chief of staff sees every role's issues" if oversees else ""))
        issue_rows(open_mine, f"ri_{t.id}_", empty="No open issues for this role.")
        if len(acted) and st.button(f"See {len(acted)} actioned", key=f"ri_act_{t.id}", type="tertiary"):
            go("Decisions", iss_view="Actioned", iss_role="All roles" if oversees else t.id)
    with tab_data:
        st.caption("The numbers behind this role. Issues and decisions are on the Issues tab.")
        for tb in [x for x in d["tables"] if x.get("tool") not in ("list_recommendations", "list_findings")]:
            st.markdown(f"**{tb['title']}**")
            if tb["error"]:
                st.error(tb["error"])
            else:
                rows = tb["rows"]
                if "title" in rows.columns:          # people read the title, not the internal id
                    keep = [c for c in ["title", "est_impact_inr", "severity", "type", "agent", "status"] if c in rows.columns]
                    rows = rows[keep + [c for c in rows.columns if c not in keep and c not in ("id", "finding_id", "calc")]]
                table(rows)
    with tab_about:
        st.markdown("**Decisions it supports**\n" + "\n".join(f"- {x}" for x in t.decisions))
        st.markdown(f"**How we prove it worked:** {t.outcome}")
        act = d["activity"]
        st.caption(f"{act['questions']} questions asked · AI ${act['cost_usd']:.2f}"
                   + ("" if act["grounded_pct"] is None else f" · {act['grounded_pct']:.0f}% of answers fully traced to data"))
    if st.button(f"Ask the {t.name}", type="primary", icon=":material/forum:"):
        go("Ask an agent", ask_agent=t.id)


def decisions_review():
    """What people did on issues in a period, the effect expected, and when the result can be judged."""
    from retail_intel.platform import issues
    days = st.segmented_control("In the last", [7, 30, 90], default=7, format_func=lambda d: f"{d} days",
                                key="dr_days") or 7
    sm = issues.actions_taken(S.conn, S.agents, days)
    c1, c2, c3 = st.columns(3)
    c1.metric("Issues acted on", sm["issues"], f"{sm['actions']} actions", delta_color="off")
    c2.metric("Expected effect", fmt_value(sm["expected_inr"], "inr"))
    c3.metric("Results due in 7 days", sm["due_soon"])
    if sm["by_type"]:
        st.caption(" · ".join(f"{k}: {v}" for k, v in sm["by_type"].items()))
    st.caption("Results take time, so each issue is judged on its own date, against its numbers on the day it was "
               "actioned. Older approvals from before 29 Nov are not listed here.")
    rows = sm["rows"]
    if rows.empty:
        st.caption("No actions in this period.")
        return
    for _, r in rows.iterrows():
        with st.container(border=True):
            tags = ([":red-background[**Critical**]"] if r["critical"] else []) + [STATUS_BADGE.get(r["status"], "")]
            st.markdown(" ".join(tags) + f" · {r['owner_name']}")
            if st.button(r["title"], key=f"dr_{r['key']}", type="tertiary", icon=":material/chevron_right:"):
                open_issue(r["key"])
            for ts, actor, what, note in r["actions"][:4]:
                st.caption(f"{_when(ts)} · {actor} · **{what}**" + (f": {str(note)[:90]}" if note else ""))
            bits = []
            if r["expected_text"]:
                bits.append(f"Expected: {r['expected_text'][:160]}"
                            + (f" ({fmt_value(r['expected_inr'], 'inr')})" if pd.notna(r["expected_inr"]) and r["expected_inr"] else ""))
            if r["review_on"]:
                bits.append(f"judge on {_when(r['review_on'])}: {r['result']}")
            if pd.notna(r["latest_items"]) and r["latest_items"] is not None and pd.notna(r["actioned_items"]) and r["actioned_items"] is not None:
                bits.append(f"{int(r['actioned_items'])} when actioned, {int(r['latest_items'])} now")
            if bits:
                st.caption(" · ".join(bits))


STATUS_BADGE = {"open": ":orange[Open]", "actioned": ":blue[Actioned]", "closed": ":gray[Closed]"}


def open_issue(key: str):
    go("Decisions", issue=key)


def _when(d) -> str:
    try:
        return pd.Timestamp(d).strftime("%d %b")
    except Exception:
        return str(d or "")


def _ref(num) -> str:
    """The issue's short reference (GB-12): small and grey on screen, always in email subjects."""
    from retail_intel.platform import issues
    return issues.ref(num, issues.prefix_of(S.client))


def issue_rows(df: pd.DataFrame, key_prefix: str, empty: str = "No issues here.", limit: int | None = None):
    """Issues as rows: tags (critical, bucket, reminder), owner, since when, rupees, title (tap), latest numbers."""
    if df.empty:
        st.caption(empty)
        return
    for _, r in (df.head(limit) if limit else df).iterrows():
        with st.container(border=True):
            imp = fmt_value(r["impact_inr"], "inr") if pd.notna(r["impact_inr"]) else ""
            tags = [":red-background[**Critical**]"] if r.get("critical") else []
            tags.append(STATUS_BADGE.get(r["status"], r["status"]))
            if r.get("reminder_due"):
                tags.append(":violet-background[**Reminder due**]")
            rf = _ref(r.get("num"))
            meta = [rf and f":gray[{rf}]", r["owner_name"], f"since {_when(r['first_seen'])}" if r.get("first_seen") else "",
                    imp and f"**{imp}**"]
            st.markdown(" ".join(tags) + " · " + " · ".join(x for x in meta if x))
            if st.button(r["title"], key=f"{key_prefix}{r['key']}", type="tertiary", icon=":material/chevron_right:"):
                open_issue(r["key"])
            line = r["next_step"]
            if pd.notna(r.get("latest_items")) and r.get("latest_items") is not None:
                line += f" · {int(r['latest_items'])} now"
                moves = [f"+{int(r['new_last_run'])} new" if r.get("new_last_run") else "",
                         f"−{int(r['cleared_last_run'])} cleared" if r.get("cleared_last_run") else ""]
                moves = [m for m in moves if m]
                if moves:
                    line += f" ({', '.join(moves)} since the last run)"
                if pd.notna(r.get("oldest_item")) and r.get("oldest_item"):
                    line += f" · oldest since {_when(r['oldest_item'])}"
            st.caption(line)


def _ask_agent_on_issue(key: str, head: dict, agent_id: str, question: str):
    t = S.by_id[agent_id]
    rf = _ref(head.get("num"))
    prompt = (f"About this open issue{' ' + rf if rf else ''}: {head['title']} (first seen {head['first_seen']}"
              + (f", {int(head['latest_items'])} items now" if head.get("latest_items") is not None
                 and pd.notna(head.get("latest_items")) else "") + "). "
              + (question.strip() or "Look into it again: what is causing it, has it changed, and what should we do now?"))
    with st.spinner(f"The {t.name} is looking into it..."):
        try:
            # one conversation per issue: a follow-up ("did you check the PO?") is read against the earlier reply
            r = Agent.from_env(S.db_path, template=t).ask(prompt, f"issue:{key}")
        except Exception as e:
            from retail_intel.agent.models import explain_ai_error
            st.session_state["_iss_note_err"] = explain_ai_error(e)
            return False
    from retail_intel.platform import issues
    issues.record_agent_reply(S.conn, key, agent_id, question.strip() or "Look into it again", r.answer, who(), S.agents)
    if r.lessons:
        st.session_state["_iss_learned"] = [l["lesson"] for l in r.lessons]
    S.persist()
    return True


def _show_lessons(found: list):
    """What an answer taught the agents (saved as a lesson every agent applies from now on)."""
    for l in found or []:
        verb = "Already known, counted again" if l.get("repeated") else "Learned"
        st.success(f"**{verb}:** {l['lesson']}  \nEvery agent applies this from the next answer. Review or undo it in "
                   "Agents and data, Learning.", icon=":material/school:")


def _action_done(key: str, msg: str):
    """After an action: say what happened, close the action form, show the issue in its new state."""
    st.session_state["_iss_note"] = msg
    st.session_state["_iss_reset"] = key
    st.rerun()


def issue_detail(key: str):
    """One issue: its data now and over time, what the agent suggests, the four actions, prepared items, history."""
    from retail_intel.platform import directory, issues
    try:
        g = issues.get(S.conn, key, S.agents)
    except ValueError:
        st.warning("This issue no longer exists.")
        st.session_state.pop("issue", None)
        return
    i, rec, f = g["issue"], g["rec"], g["finding"]
    if st.button("All issues", icon=":material/arrow_back:", key="iss_back", type="tertiary"):
        st.session_state.pop("issue", None); st.rerun()
    imp = fmt_value(i["impact_inr"], "inr") if pd.notna(i["impact_inr"]) else ""
    tags = ([":red-background[**Critical**]"] if i.get("critical") else []) + [STATUS_BADGE.get(i["status"], i["status"])]
    if i.get("reminder_due"):
        tags.append(":violet-background[**Reminder due**]")
    rf = _ref(i.get("num"))
    st.markdown(" ".join(tags) + (f" · :gray[{rf}]" if rf else "") + f" · **{i['owner_name']}** · since {_when(i['first_seen'])}" + (f" · **{imp}**" if imp else ""))
    st.subheader(i["title"])
    if i["status"] == "actioned":
        st.caption(f"Last action: {i['last_action'] or '-'} · "
                   + (f"check back on {_when(i['reminder_on'])}" if i["reminder_on"] else "no reminder"))
    elif i["status"] == "closed":
        st.caption(f"Closed: {i['next_step']}")
    if i["status"] == "open":                           # what acting on it is worth (Decide this week)
        from retail_intel.platform import decide
        try:
            e = decide.effect(S.conn, dict(i), decide._gm(S.conn))
        except Exception:
            e = None
        if e and e.get("profit") is not None:
            st.info(f"**{e['decision']}** · over the next 30 days: about {fmt_value(e['profit'], 'inr')} of profit"
                    + (f", {fmt_value(e['cash'], 'inr')} of cash" if e.get("cash") else "") + f".  \n{e['how']}",
                    icon=":material/trending_up:")

    # the data: now, and over time
    with st.container(border=True):
        st.markdown("**The data**")
        sn = g["snapshots"]
        if len(sn):
            hist = " → ".join(f"{int(x['items'])} on {_when(x['date'])}" if pd.notna(x["items"]) else
                              f"{'still there' if x['is_current'] else 'gone'} on {_when(x['date'])}" for _, x in sn.tail(6).iterrows())
            st.caption(f"Each agent run: {hist}")
        ch = issues.item_changes(S.conn, key)
        if ch.get("previous_run"):
            st.markdown(f"Since the last run ({_when(ch['previous_run'])}): **+{ch['new_last_run']} new**, "
                        f"**−{ch['cleared_last_run']} cleared**, {ch['now']} now"
                        + (f" · oldest waiting since {_when(ch['oldest'])}" if ch.get("oldest") else ""))
        if ch.get("actioned_on"):
            st.markdown(f"Since you acted ({_when(ch['actioned_on'])}): **{ch['new_since_action']} new**, "
                        f"{ch['still_from_before']} of the earlier ones still there, {ch['cleared_since_action']} cleared")
        rows = issues.data_rows(S.conn, S.client, key, with_age=True)
        if len(rows):
            table(rows.head(200))
            st.download_button("Download all rows (CSV)", ae.to_csv(rows), file_name=f"{key.replace(':', '_')}.csv",
                               key=f"iss_dl_{key}")
        elif f is not None:
            st.caption(f"How it was estimated: {f.get('calc') or '-'}")
    if rec is not None:
        st.markdown(f"**The agent suggests:** {rec['action']}")
    q = g["question"]
    if q is not None and q["status"] != "answered":
        with st.container(border=True):
            st.markdown(f"**The agent asks you:** {q['question']}")
            ans = st.text_input("Your answer", key=f"iss_q_{key}")
            if st.button("Save answer", key=f"iss_qb_{key}", disabled=not allowed("answer")) and ans.strip():
                answer_question(S.conn, q["finding_id"], ans.strip()); S.persist(); st.rerun()

    # the actions: what is offered depends on where the issue is
    if st.session_state.pop("_iss_reset", None) == key:          # an action just finished: close the action form
        for k in [k for k in st.session_state if k.startswith(("iss_act_", "iss_cn_", "iss_rmn_", "iss_aq_", "iss_msg_"))]:
            st.session_state.pop(k, None)
    menu = (["Remind me"] if i["status"] == "closed" else
            ["Ask the agent", "Send to a person", "Remind me", "Close"])
    with st.container(border=True):
        st.markdown("**Take action**" if i["status"] != "closed" else
                    "**This issue is closed.** Reopen it, or set a reminder to look at it again.")
        if st.session_state.get("_iss_note"):
            st.success(st.session_state.pop("_iss_note"))
        if st.session_state.get("_iss_learned"):
            _show_lessons([dict(lesson=x) for x in st.session_state.pop("_iss_learned")])
        choice = st.segmented_control("Action", menu, key=f"iss_act_{key}", label_visibility="collapsed") or ""
        if choice == "Ask the agent":
            agents = [a.id for a in S.agents]
            who_ag = st.selectbox("Which agent", agents, index=agents.index(i["owner"]) if i["owner"] in agents else 0,
                                  format_func=agent_name, key=f"iss_ag_{key}")
            if who_ag != i["owner"]:
                st.caption(f"The issue will move to the {agent_name(who_ag)}.")
            qtext = st.text_area("What should it look into?", key=f"iss_aq_{key}",
                                 placeholder="e.g. which of these orders are COD, and are they all from one warehouse?")
            if st.button("Ask", type="primary", key=f"iss_ask_{key}", disabled=not allowed("ask")):
                if _ask_agent_on_issue(key, i, who_ag, qtext):
                    _action_done(key, "The agent replied: see below.")
            if st.session_state.get("_iss_note_err"):
                st.error(st.session_state.pop("_iss_note_err"))
            st.caption("The reply is kept on this issue. The issue stays open until someone acts.")
        elif choice == "Send to a person":
            d = directory.table(S.client)
            opts = [f"{r.kind}:{r.key}" for r in d.itertuples()] + ["other"]
            lab = {f"{r.kind}:{r.key}": f"{r.name} <{r.email}>" for r in d.itertuples()}
            pick = st.selectbox("To", opts, format_func=lambda x: lab.get(x, "Someone else (type the email)"), key=f"iss_to_{key}")
            if pick == "other":
                c1, c2 = st.columns(2)
                to_name = c1.text_input("Name", key=f"iss_tn_{key}")
                to_email = c2.text_input("Email", key=f"iss_te_{key}")
            else:
                row = d[(d["kind"] + ":" + d["key"]) == pick].iloc[0]
                to_name, to_email = row["name"], row["email"]
            msg = st.text_area("Message", key=f"iss_msg_{key}",
                               value=f"Please look into this: {i['title']}." + (f"\n\nSuggested: {rec['action']}" if rec is not None else ""))
            c1, c2 = st.columns(2)
            attach = c1.checkbox("Attach the data", value=True, key=f"iss_att_{key}")
            rem = c2.date_input("Check back on", value=pd.Timestamp(issues.default_reminder(key)).date(), key=f"iss_rd_{key}")
            if st.button("Send", type="primary", key=f"iss_send_{key}", disabled=not allowed("approve")):
                try:
                    out = issues.send_to_person(S.conn, S.client, key, to_email, to_name, msg, who(), S.agents,
                                                attach=attach, reminder_on=str(rem))
                    S.persist()
                    _action_done(key, f"Sent ({out['delivery']}). The issue moved to Actioned.")
                except ValueError as e:
                    st.error(str(e))
        elif choice == "Remind me":
            rem = st.date_input("Remind me on", value=pd.Timestamp(issues.default_reminder(key)).date(), key=f"iss_rm_{key}")
            note = st.text_input("Note (optional)", key=f"iss_rmn_{key}")
            if st.button("Set reminder", type="primary", key=f"iss_rms_{key}", disabled=not allowed("forward")):
                issues.remind(S.conn, key, str(rem), who(), note); S.persist()
                _action_done(key, f"Reminder set for {_when(rem)}. The issue is in Actioned.")
            st.caption("The issue moves to Actioned and comes back as 'Reminder due' on that date."
                       if i["status"] != "closed" else "The issue is reopened as Actioned with this reminder.")
        elif choice == "Close":
            note = st.text_input("What happened?", key=f"iss_cn_{key}", placeholder="e.g. warehouse dispatched them on Friday")
            if st.button("Close issue", type="primary", key=f"iss_cl_{key}", disabled=not allowed("forward")):
                try:
                    issues.close(S.conn, key, note, who()); S.persist()
                    _action_done(key, "Closed. You can reopen it or set a reminder here.")
                except ValueError as e:
                    st.error(str(e))
            st.caption("If the agents still detect it a week later, it reopens.")
        if i["status"] == "actioned" and i["reminder_on"]:
            if st.button("Remove reminder", key=f"iss_rr_{key}", disabled=not allowed("forward")):
                issues.remind(S.conn, key, None, who()); S.persist(); st.rerun()
        if i["status"] != "open" and st.button("Reopen", key=f"iss_ro_{key}", disabled=not allowed("forward"),
                                               type="primary" if i["status"] == "closed" else "secondary"):
            issues.reopen(S.conn, key, who(), "reopened by hand"); S.persist()
            _action_done(key, "Reopened: the issue is back in Open.")

    # what the agent prepared
    prep = g["prepared"]
    if len(prep):
        st.markdown(f"**Prepared by the agent ({len(prep)})**: sent only if you choose")
        for _, a in prep.iterrows():
            with st.expander(f"{a['subject']} → {a['to_name']}"):
                st.text(a["body"][:1500])
                if a.get("attachment_name"):
                    st.download_button(f"Download {a['attachment_name']}", a["attachment_csv"] or "",
                                       file_name=a["attachment_name"], key=f"iss_pd_{a['id']}")
                c1, c2 = st.columns(2)
                if c1.button("Send", type="primary", key=f"iss_ps_{a['id']}", disabled=not allowed("approve")):
                    issues.send_prepared(S.conn, key, int(a["id"]), who()); S.persist(); st.rerun()
                if c2.button("Discard", key=f"iss_px_{a['id']}", disabled=not allowed("approve")):
                    issues.discard_prepared(S.conn, key, int(a["id"]), who()); S.persist(); st.rerun()
    # agent replies, then the full record
    h = g["history"]
    replies = h[h["event"] == "agent replied"] if len(h) else h
    for _, e in replies.head(3).iterrows():
        with st.container(border=True):
            st.markdown(f"**{agent_name(e['actor'])} replied** · {str(e['ts'])[:16].replace('T', ' ')}")
            st.markdown(e["note"])
    if len(h):
        with st.expander(f"Everything that happened ({len(h)})"):
            for _, e in h.iterrows():
                actor = agent_name(e["actor"]) if e["actor"] in S.by_id else e["actor"]
                note = e["note"] if e["event"] != "agent replied" else (str(e["note"])[:120] + "...")
                st.caption(f"{str(e['ts'])[:16].replace('T', ' ')} · {actor} · {e['event']}" + (f": {note}" if note else ""))


def page_decisions():
    from retail_intel.platform import issues
    if st.session_state.get("issue"):
        issue_detail(st.session_state["issue"])
        return
    page_header("Issues", "Open issues need an action: ask the agent, send to a person, set a reminder, or close with "
                "a note. Actioned issues leave the role's list; reminders bring them back.")
    allis = issues.list_issues(S.conn, S.agents)
    n = issues.counts(S.conn, S.agents)
    tab_iss, tab_review, tab_sent, tab_log = st.tabs([f"Issues ({n['open']} open)", "Actions taken", "Sent", "Findings log"])
    with tab_iss:
        if st.session_state.get("iss_view") not in ("Open", "Actioned", "Closed"):
            st.session_state["iss_view"] = "Open"
        view = st.segmented_control("Show", ["Open", "Actioned", "Closed"], key="iss_view",
                                    format_func=lambda v: {"Open": f"Open ({n['open']})",
                                                           "Actioned": f"Actioned ({n['actioned']})",
                                                           "Closed": f"Closed ({n['closed']})"}[v]) or "Open"
        c1, c2, c3 = st.columns([1.4, 1.4, 1])
        go_to = c3.text_input("Go to issue", key="iss_goto", placeholder=_ref(1) or "#1")
        if go_to.strip():
            hit = issues.key_for_ref(S.conn, go_to)
            if hit:
                go("Decisions", issue=hit, iss_goto="")       # clears the box for when you come back
            else:
                c3.caption(f"No issue {go_to.strip()}.")
        roles = ["All roles"] + [a.id for a in S.agents if "*" not in a.finding_types]
        if st.session_state.get("iss_role") not in roles:
            st.session_state["iss_role"] = "All roles"          # the chief of staff answers for all roles
        role = c1.selectbox("Role", roles, format_func=lambda x: x if x == "All roles" else agent_name(x), key="iss_role")
        rem = "All"
        if view == "Actioned":
            rem = c2.selectbox("Reminders", ["All", "Reminder due", "With reminder", "No reminder"], key="iss_rem")
        df = allis[allis["status"] == view.lower()] if len(allis) else allis
        if role != "All roles" and len(df):
            df = df[df["owner"] == role]
        if rem != "All" and len(df):
            df = {"Reminder due": df[df["reminder_due"].astype(bool)],
                  "With reminder": df[df["reminder_on"].notna()],
                  "No reminder": df[df["reminder_on"].isna()]}[rem]
        if n["reminder_due"] and view != "Actioned":
            st.caption(f"{n['reminder_due']} actioned issue(s) have a reminder due: see Actioned.")
        issue_rows(df, "il_", empty="Nothing here.")
    with tab_review:
        decisions_review()
    with tab_sent:
        action_list(ae.list_actions(S.conn)[lambda d: d["status"].isin(["sent", "failed", "rejected"])], "st_",
                    empty="Nothing sent yet.")
    with tab_log:
        st.caption("Every finding the checks raised, current and past. Open issues are on the Issues tab.")
        only_current = st.toggle("Only current issues", value=True)
        f = db.read(S.conn, "select * from findings " + ("where is_current = 1 " if only_current else "") +
                    "order by case severity when 'high' then 0 when 'medium' then 1 else 2 end, est_impact_inr desc")
        for _, r in f.iterrows():
            impact = f" · {fmt_value(r['est_impact_inr'], 'inr')}" if pd.notna(r["est_impact_inr"]) else ""
            with st.expander(f"{severity_label(r['severity'])}  {r['title']}{impact}"):
                st.markdown(f"**Suggested action:** {r['action']}")
                st.caption(f"How it was estimated: {r['calc']}")


def page_trends():
    page_header("Trends and stock", "How sales, the website and fulfilment are moving, and where stock needs attention.")
    tab_sales, tab_stock = st.tabs(["Sales and website", "Stock and expiry"])
    with tab_sales:
        days = st.segmented_control("Period", [30, 90, 180, 365], default=90, format_func=lambda d: f"{d} days") or 90
        start = shift(S.today, -days + 1)
        with st.container(border=True):
            card_title("Net sales and gross margin per day", "Rupees, ex-GST")
            st.line_chart(sales.daily(S.conn, start, S.today).set_index("date")[["net_revenue", "gross_margin"]],
                          color=CHART[:2], height=260)
        c1, c2 = st.columns(2, gap="medium")
        with c1.container(border=True):
            card_title("Checkout to purchase", "Share of checkouts that became orders")
            st.line_chart(ff.daily_funnel(S.conn, start, S.today).set_index("date")[["checkout_to_purchase"]],
                          color=CHART[0], height=200)
        with c2.container(border=True):
            card_title("Hours from order to dispatch", "Daily average")
            st.line_chart(ff.daily_fulfilment(S.conn, start, S.today).set_index("date")[["avg_dispatch_hours"]],
                          color=CHART[2], height=200)
        st.markdown("**Category performance**")
        table(sales.by_category(S.conn, start, S.today).round(1))
    with tab_stock:
        st.markdown("**Out of stock now or recently**")
        table(inventory.stockout_events(S.conn, S.today, min_days=2, min_lost_units=5).head(15).round(1))
        st.markdown("**Less than a week of cover**")
        table(inventory.low_stock(S.conn, S.today).round(1))
        st.markdown("**Batches that will not sell before expiry**")
        ex = inventory.expiry_exposure(S.conn, S.today)
        table(ex.round(1))
        if len(ex):
            pick = st.selectbox("Test markdowns on", [f"{r['name']} / {r['batch_no']}" for _, r in ex.iterrows()])
            name, batch = pick.split(" / ")
            sku = ex[(ex["name"] == name) & (ex["batch_no"] == batch)]["master_sku_id"].iloc[0]
            table(inventory.markdown_scenarios(S.conn, sku, batch, S.today))
            st.caption(f"Assumes demand rises {context(S.conn)['markdown_elasticity']}% per 1% discount. An assumption, not measured.")
        st.markdown("**Slow movers**")
        table(inventory.slow_movers(S.conn, S.today).round(1))


# ------------------------------------------------------------------------------------------------ Business
@st.cache_data(show_spinner="Working out the KPIs...", max_entries=32)
def _scorecard(db_path: str, version: str, today: str, period: str, rows: tuple) -> pd.DataFrame:
    """The KPI table for one period, kept until the data changes (version) or the person changes their list."""
    from retail_intel.metrics import scorecard as sc
    from retail_intel.platform.catalog import load_client
    c = db.connect(db_path)
    try:
        return sc.compute(c, today, period, list(rows), load_client())
    finally:
        c.close()


def _data_version() -> str:
    try:
        return str(S.conn.execute("select max(run_at) from pipeline_runs").fetchone()[0])
    except Exception:
        return "0"


def _scorecard_editor(choice: dict):
    """One tick list of every KPI by group: show it in the table, and/or pin it as a tile on top (six at most)."""
    from retail_intel.metrics import scorecard as sc
    cat = sc.catalogue()
    with st.popover("Add or remove KPIs", icon=":material/tune:"):
        st.caption(f"Tick **Show** to keep a KPI in the table, **Tile** to pin it on top (up to {sc.MAX_TILES}). "
                   "Saved for you only.")
        grid = pd.DataFrame([dict(group=m.group, kpi=m.label, show=m.name in choice["rows"], tile=m.name in choice["tiles"])
                             for m in cat])
        out = st.data_editor(grid, key="sc_editor", hide_index=True, disabled=["group", "kpi"], height=420,
                             column_config={"group": st.column_config.TextColumn("Group", width="small"),
                                            "kpi": st.column_config.TextColumn("KPI", width="medium"),
                                            "show": st.column_config.CheckboxColumn("Show", width="small"),
                                            "tile": st.column_config.CheckboxColumn("Tile", width="small")})
        c1, c2 = st.columns(2)
        if c1.button("Save", type="primary", key="sc_save"):
            names = [m.name for m in cat]
            rows = [n for n, on in zip(names, out["show"]) if on]
            tiles = [n for n, on in zip(names, out["tile"]) if on]
            keep = [n for n in choice["tiles"] if n in tiles] + [n for n in tiles if n not in choice["tiles"]]
            try:
                sc.set_choice(S.conn, rows, keep, who()); S.persist(); st.rerun()
            except ValueError as e:
                st.error(str(e))
        if c2.button("Show all again", key="sc_reset"):
            sc.set_choice(S.conn, None, user=who()); S.persist(); st.session_state.pop("sc_editor", None); st.rerun()


def _scorecard_tables(df: pd.DataFrame, with_defs: bool = False):
    """The KPIs in their groups: this period, the one before, the change (green when it moved the right way)."""
    from retail_intel.metrics import scorecard as sc
    colour = {"good": "color:#1F7A4D;font-weight:600", "bad": "color:#B42318;font-weight:600", "": ""}
    for g in sc.GROUPS:
        part = df[df["group"] == g]
        if part.empty:
            continue
        st.markdown(f"**{g}**" + ("  \n<span style='color:#6B6A65;font-size:.85rem'>As things stand today, whatever "
                                  "the period</span>" if g == "Right now" else ""), unsafe_allow_html=True)
        cols = ["kpi", "this_period", "previous_period", "change", "agreed"] + (["definition"] if with_defs else []) + ["tone"]
        show = part[cols].reset_index(drop=True)
        tones = show.pop("tone")
        sty = show.style.apply(lambda col: [colour[t] for t in tones] if col.name == "change" else [""] * len(col))
        st.dataframe(sty, hide_index=True, height=35 * (len(show) + 1) + 3,
                     column_config={"kpi": st.column_config.TextColumn("KPI", width="large"),
                                    "this_period": "This period", "previous_period": "Previous period",
                                    "change": "Change", "agreed": st.column_config.TextColumn(
                                        "Definition agreed", help="Signed off by the client (Agents and data, Definitions)"),
                                    "definition": st.column_config.TextColumn("Definition", width="large")})


def data_health_banner(where: str):
    """While a feed is late, stale, partial or changed, say so above the numbers that use it."""
    from retail_intel.platform import data_health
    try:
        w = data_health.warnings(S.conn)
    except Exception:
        return
    if not w:
        return
    with st.container(border=True):
        st.markdown(":orange-background[**Data health**] " + (w[0] if len(w) == 1 else f"{len(w)} feeds need a look:"))
        if len(w) > 1:
            st.markdown("\n".join(f"- {x}" for x in w))
        if st.button("Details: Agents and data, Data health tab", key=f"dh_go_{where}", type="tertiary",
                     icon=":material/chevron_right:"):
            go("Agents and data")


def page_business():
    from retail_intel.metrics import customers as cu, pnl, scorecard as sc
    st.markdown(HOME_CSS, unsafe_allow_html=True)
    page_header("Business", "Every number that runs the business: pick a period, see it against the period before, "
                "and open the detail below.")
    data_health_banner("biz")
    pick = st.segmented_control("Period", sc.PERIODS, default="Last 28 days", key="biz_period") or "Last 28 days"
    start, end, ps, pe = sc.periods(S.today)[pick]
    choice = sc.get_choice(S.conn, who())
    df = _scorecard(S.db_path, _data_version(), S.today, pick, tuple(dict.fromkeys(choice["rows"] + choice["tiles"])))
    covered = (df["previous_period"] != "–").any() if len(df) else False
    st.caption(f"{start} to {end}, compared with {ps} to {pe}." if covered else
               f"{start} to {end}. The data does not reach back far enough to compare with the period before.")

    # tiles: the person's pinned KPIs
    from style import esc
    by = df.set_index("name") if len(df) else pd.DataFrame()
    tiles = []
    for n in choice["tiles"]:
        if n not in by.index:
            continue
        r = by.loc[n]
        note = (f"{r['change']} vs previous" if r["change"] else ("now" if r["kind"] == "now" else ""))
        tiles.append(dict(label=r["kpi"], text=r["this_period"], note=note, tone=r["tone"]))
    if tiles:
        st.markdown(_tiles_html(tiles), unsafe_allow_html=True)

    # all KPIs
    head_l, head_r = st.columns([3, 1.4])
    head_l.markdown(f'<div class="ri-label">All KPIs ({len(df[df["name"].isin(choice["rows"])]) if len(df) else 0})</div>',
                    unsafe_allow_html=True)
    with head_r:
        _scorecard_editor(choice)
    rows = df[df["name"].isin(choice["rows"])] if len(df) else df
    if rows.empty:
        st.info("No KPIs chosen. Use Add or remove KPIs.")
    else:
        from retail_intel.platform.definitions import kpi_approvals
        from retail_intel.metrics.scorecard import by_name
        appr, cat_ = kpi_approvals(S.conn), by_name()
        rows = rows.assign(agreed=rows["name"].map(lambda k: "✓ " + appr[k].split(" on ")[0] if appr.get(k) else "not yet"),
                           definition=rows["name"].map(lambda k: cat_[k].definition if k in cat_ else ""))
        _scorecard_tables(rows, st.toggle("Show definitions", key="sc_defs"))
        hidden = len(sc.catalogue()) - len(choice["rows"])
        st.caption("Percentages change in points (pts); amounts and counts in %. Customer and website numbers are the "
                   "website's only." + (f" {hidden} KPIs hidden: Add or remove KPIs to bring them back." if hidden else ""))

    # detail
    st.markdown('<div class="ri-label">Detail</div>', unsafe_allow_html=True)
    tab_pl, tab_ch, tab_cu, tab_fn = st.tabs(["P&L", "Channels", "Customers", "Website funnel"])
    with tab_pl:
        by_ = st.segmented_control("Columns", ["Channel", "Month"], default="Channel", key="pl_by") or "Channel"
        stt = pnl.statement(S.conn, start, end, by_.lower(), S.client)
        if stt.empty:
            st.info("No sales in this period.")
        else:
            show = (stt.drop(columns=["% of net revenue"]) / 1e5).round(1)
            show["% of net revenue"] = stt["% of net revenue"]
            show = show.reset_index()
            st.caption("Rupees lakh, ex-GST; costs are negative. "
                       + ("Fixed costs and EBITDA are for the business as a whole. " if by_ == "Channel" else "")
                       + "Channel rates are typical assumptions until the client's contracts are entered "
                       "(client setup, [pnl.channels.*]).")
            bold = set(pnl.TOTALS)
            st.dataframe(show.style.apply(lambda r: ["font-weight:700" if r["line"] in bold else "" for _ in r], axis=1)
                         .format(precision=1, na_rep=""), hide_index=True, height=35 * (len(show) + 1) + 3)
        tr = pnl.monthly_trend(S.conn, shift(S.today, -364), S.today, S.client)
        if len(tr):
            with st.container(border=True):
                card_title("Margins month by month", "% of net revenue, last 12 months")
                st.line_chart(tr.set_index("month")[[c for c in ["gross_margin_pct", "cm1_pct", "cm2_pct", "ebitda_pct"]
                                                     if c in tr]].rename(columns=pretty_name), color=CHART, height=260)
    with tab_ch:
        ce = pnl.channel_economics(S.conn, start, end, S.client)
        if len(ce):
            st.caption("Cost to serve = commission and fees, shipping, payment gateway and COD, packaging. "
                       "ROAS = net revenue per rupee of ads.")
            table(ce)
            with st.container(border=True):
                card_title("Where each channel's rupee goes", "% of net revenue")
                st.bar_chart(ce.set_index("channel")[["cm2_pct", "cost_to_serve_pct"]].rename(columns=pretty_name),
                             color=CHART[:2], height=260, stack=False)
        else:
            st.info("No sales in this period.")
    with tab_cu:
        mo = cu.monthly(S.conn, S.today)
        if mo.empty:
            st.info("No website customers in the data.")
        else:
            st.caption("Website customers only: marketplaces and quick commerce do not share who bought.")
            with st.container(border=True):
                card_title("Customers per month", "New and returning (website)")
                st.bar_chart(mo.set_index("month")[["new_customers", "returning_customers"]].rename(columns=pretty_name),
                             color=CHART[:2], height=260)
            table(mo)
            st.markdown("**Do new customers come back?** Share of each month's new customers who ordered again later")
            table(cu.cohorts(S.conn, S.today))
    with tab_fn:
        f = cu.funnel_monthly(S.conn, S.today)
        if len(f):
            with st.container(border=True):
                card_title("Website conversion", "Orders per 100 sessions")
                st.line_chart(f.set_index("month")[["conversion_pct"]].rename(columns=pretty_name), color=CHART[0], height=220)
            table(f)


# ------------------------------------------------------------------------------------------------ Admin
def people_and_access():
    """Who may sign in and with which role; who receives the agents' emails."""
    from retail_intel.platform import access, directory
    mode = getattr(S, "auth_mode", "open")
    mode_text = {"sso": "Google sign-in: only the people below (and ADMIN_EMAILS) can enter.",
                 "accounts": "Email and password: the people below sign in with their own password; browsers they "
                             "ticked 'keep me signed in' on stay signed in for 30 days.",
                 "password": "Shared app password: everyone with the password is one 'shared login' "
                             f"({access.shared_user()['role']}). Set ADMIN_EMAILS and ADMIN_PASSWORD to give each person "
                             "their own sign-in.",
                 "open": "Open demo: anyone with the link is an admin. Set ADMIN_EMAILS and ADMIN_PASSWORD in Secrets."}
    st.markdown(f"**Sign-in:** {mode_text.get(mode, '')}  \n**You:** {who()} ({S.user['role'] if getattr(S, 'user', None) else '-'})")
    with st.expander("What each role can do"):
        table(pd.DataFrame([dict(role=r, can=", ".join(access.PERMISSIONS[p] for p in ps if p != "view"))
                            for r, ps in access.ROLES.items()]))
    m = access.members(S.conn)
    if len(m):
        show = m.assign(active=m["active"].map({1: "yes", 0: "no"}),
                        password=m["pw_hash"].notna().map({True: "set", False: "-"}) if "pw_hash" in m else "-")
        table(show[[c for c in ["email", "name", "role", "active", "password", "last_login", "added_by"] if c in show]])
    if allowed("manage_members"):
        st.markdown("**Add a person**")
        with st.form("member_add", clear_on_submit=True):
            c1, c2, c3 = st.columns([2, 1.4, 1])
            email = c1.text_input("Email")
            name = c2.text_input("Name")
            role = c3.selectbox("Role", list(access.ROLES), index=1)
            if st.form_submit_button("Add person", type="primary"):
                try:
                    access.add_member(S.conn, email, role, name, by=who())
                    first = access.first_password()
                    access.set_password(S.conn, email, first, must_change=True, by=who())
                    S.persist()
                    st.session_state["_new_pw"] = (email.strip().lower(), first)
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))
        if st.session_state.get("_new_pw"):
            em, pw = st.session_state["_new_pw"]
            st.success(f"Send {em} the app link and this first password (shown once). They choose their own at first sign-in.")
            st.code(pw, language=None)
            if st.button("Done, I have sent it", key="np_done"):
                st.session_state.pop("_new_pw"); st.rerun()
        if len(m):
            c1, c2, c3 = st.columns([2, 1, 1])
            pick = c1.selectbox("Person", list(m["email"]), key="mem_pick")
            if c2.button("Reset password", key="mem_reset"):
                first = access.first_password()
                access.set_password(S.conn, pick, first, must_change=True, by=who()); S.persist()
                st.session_state["_new_pw"] = (pick, first); st.rerun()
            if c3.button("Remove access", key="mem_off_b"):
                try:
                    access.set_active(S.conn, pick, False, by=who()); S.persist(); st.rerun()
                except ValueError as e:
                    st.error(str(e))
    else:
        st.caption("Only admins can add people or change roles.")

    st.markdown("**Who receives the agents' emails**")
    st.caption("Agents can only send to these addresses. Addresses ending in .example are demo ones: those emails stay "
               "in the outbox, or go to DEMO_EMAIL_TO if set. Saved privately, never in the code.")
    d = directory.table(S.client)
    table(d.rename(columns={"kind": "type", "key": "id"}))
    if allowed("manage_members"):
        with st.form("dir_edit"):
            opts = [f"{r.kind}:{r.key}" for r in d.itertuples()]
            pick = st.selectbox("Who", opts, format_func=lambda x: f"{d.set_index(['kind', 'key']).loc[tuple(x.split(':', 1)), 'name']} ({x})")
            c1, c2 = st.columns(2)
            nm = c1.text_input("Name (as it appears in emails)")
            em = c2.text_input("Email address")
            if st.form_submit_button("Save address", type="primary"):
                kind, key = pick.split(":", 1)
                try:
                    cur = d.set_index(["kind", "key"]).loc[(kind, key)]
                    directory.save(S.conn, S.client, kind, key, nm or cur["name"], em, by=who()); S.persist()
                    st.success("Saved. New emails go to this address."); st.rerun()
                except ValueError as e:
                    st.error(str(e))


def schedule_settings():
    """When the agents run on their own."""
    from datetime import datetime, timezone

    from retail_intel.platform import scheduler as sc
    s = sc.get(S.conn, S.client)
    now = datetime.now(timezone.utc)
    nxt = sc.next_slot(s, now)
    st.markdown(f"**Now:** {sc.describe(s)}" + (f"  \nNext run: {nxt.strftime('%a %d %b, %H:%M')}" if nxt and s["enabled"] else ""))
    st.caption("A run checks outcomes and runs the agent routines: hand-overs between agents and actions prepared for "
               "your approval. Nothing reaches anyone outside without approval. Runs happen even when nobody has the "
               "app open, once the GitHub schedule is switched on (see the setup guide).")
    with st.form("sched"):
        on = st.toggle("Run on a schedule", value=s["enabled"])
        mode = st.radio("How", ["times", "every"], index=["times", "every"].index(s["mode"]), horizontal=True,
                        format_func=lambda m: "At set times of day" if m == "times" else "Every few hours")
        times = st.text_input("Times of day (24-hour, comma separated)", ", ".join(s["times"]))
        c1, c2, c3 = st.columns(3)
        every = c1.number_input("Every (hours)", 1, 24, int(s["every_hours"]))
        ws = c2.text_input("From", s["window_start"])
        we = c3.text_input("Until", s["window_end"])
        days = st.multiselect("Days", sc.DAYS, default=s["days"], format_func=str.title)
        mail = st.toggle("Email me a short summary after a run that finds something new", value=s["email_summary"])
        if st.form_submit_button("Save schedule", type="primary", disabled=not allowed("edit_schedule")):
            try:
                sc.save(S.conn, dict(enabled=on, mode=mode, times=times.split(","), every_hours=every, window_start=ws,
                                     window_end=we, days=days, tz=s["tz"], email_summary=mail))
                S.persist()
                st.success("Saved.")
                st.rerun()
            except ValueError as e:
                st.error(str(e))
    c1, _ = st.columns([1.3, 3])
    if c1.button("Run now", icon=":material/play_arrow:", key="sched_run", disabled=not allowed("run_routines")):
        out = sc.run_routine(S.conn, S.client, S.agents, "manual", "app")
        S.persist()
        st.success(f"{out['new_items']} new items." if out["new_items"] else "Nothing new: the team is up to date.")
    r = sc.runs(S.conn)
    if len(r):
        st.markdown("**Recent runs**")
        table(r.rename(columns={"ts": "when (UTC)", "new_items": "new"})[["when (UTC)", "trigger", "source", "new", "summary"]])


def demo_reset_panel():
    """Admins on the built-in demo: start the demo again from a clean slate."""
    from retail_intel.platform.catalog import is_demo
    if not is_demo() or not allowed("manage_members"):
        return
    st.markdown("**Reset the demo**")
    st.caption("Builds the demo data again (a year of sales to 29 Nov 2026) and clears every issue, action, question "
               "and agent run, then runs the agents once. People, sign-ins, email addresses, tiles and the schedule "
               "stay. Takes about two minutes; the app is busy meanwhile.")
    sure = st.checkbox("Yes, clear the demo history", key="reset_sure")
    if st.button("Reset demo", icon=":material/restart_alt:", disabled=not sure, key="reset_demo"):
        from retail_intel.config import SOURCE_DIR, TRUTH_DIR
        from retail_intel.platform import demo_reset, scheduler as sc
        with st.spinner("Rebuilding the demo..."):
            r = demo_reset.rebuild_data(SOURCE_DIR, TRUTH_DIR, S.db_path, use_bundle=True)
            if r["status"] != "ok":
                st.error("The data check stopped the rebuild:\n\n" + r["blockers"].to_string(index=False))
                return
            demo_reset.clear_state(S.conn, getattr(S, "store", None))
            sc.run_routine(S.conn, S.client, S.agents, "demo reset", "app")
            S.persist()
        st.cache_data.clear()
        st.session_state.pop("reset_sure", None)
        st.success("Demo reset.")
        st.rerun()


def learning_panel():
    """What the agents learned from corrections in the chat: in use now, and the product gaps queued for the build."""
    from retail_intel.agent import lessons as L
    df = L.all_lessons(S.conn)
    st.caption("Nobody trains anything by hand. When someone corrects an agent in the chat, or an agent notices a gap "
               "itself, it saves a lesson that every agent applies from the next answer. Facts about this business stay "
               "here; gaps in the product's logic are also queued for the next common build, so every client gets the fix.")
    if df.empty:
        st.info("No lessons yet. Correct an agent in Ask an agent (\"did you check the open PO?\") and it appears here.")
        return
    live = df[(df["active"] == 1) & (df["build_status"] != "built")]
    queue = df[(df["scope"] == "product") & df["build_status"].isin(["new", "in_build"])]
    c = st.columns(3)
    c[0].metric("Lessons in use", len(live))
    c[1].metric("About this business", int((live["scope"] == "client").sum()))
    c[2].metric("Queued for the build", len(queue))
    show = df.assign(status=df.apply(lambda r: "forgotten" if not r["active"] else
                                     ("built into the product" if r["build_status"] == "built" else "in use"), axis=1),
                     scope=df["scope"].map({"client": "this business", "product": "product gap"}))
    table(show[["id", "lesson", "scope", "kind", "source", "uses", "status", "build_status", "created_at"]]
          .rename(columns={"uses": "repeated", "build_status": "build"}))
    if allowed("edit_rules"):
        with st.container(border=True):
            card_title("Change a lesson", "Forget it if it is wrong; mark a product gap once a build handles it")
            pick = st.selectbox("Lesson", list(df["id"]), key="ls_pick",
                                format_func=lambda i: f"#{i} " + df.set_index("id").loc[i, "lesson"][:90])
            a, b, c2, d = st.columns(4)
            if a.button("Forget", key="ls_forget"):
                L.update(S.conn, pick, active=0); S.persist(); st.rerun()
            if b.button("Keep for this business only", key="ls_client"):
                L.update(S.conn, pick, scope="client", build_status="not_needed"); S.persist(); st.rerun()
            if c2.button("Mark built", key="ls_built"):
                L.update(S.conn, pick, build_status="built"); S.persist(); st.rerun()
            if d.button("Use again", key="ls_on"):
                L.update(S.conn, pick, active=1); S.persist(); st.rerun()
    st.download_button("Download the build queue (for the next build session)", L.build_queue_markdown(S.conn, S.client.name),
                       file_name="build_queue.md", mime="text/markdown", icon=":material/download:", key="ls_dl")


def page_setup():
    page_header("Agents and data", "Which agents run and what data they need, the rules behind every number, "
                "and whether the data can be trusted.")
    tab_agents, tab_sched, tab_people, tab_defs, tab_health, tab_learn = st.tabs(
        ["Agent catalog", "Schedule", "People and access", "Definitions", "Data health", "Learning"])
    with tab_learn:
        learning_panel()
    with tab_people:
        people_and_access()
    with tab_sched:
        schedule_settings()
        demo_reset_panel()
    with tab_agents:
        have = available_streams(S.client)
        rows = []
        for t in S.templates.values():
            rd = readiness(t, S.client)
            rows.append(dict(agent=t.name, role=t.role, status="running" if rd["ready"] and rd["enabled"] else
                             ("switched off" if rd["ready"] else rd["reason"]), autonomy=t.autonomy_label,
                             judged_on=t.north_star or "-", problems="; ".join(validate(t)) or "-"))
        table(pd.DataFrame(rows))
        with st.expander("How each agent is instructed (its constitution)"):
            from retail_intel.agent.lessons import active as _active
            from retail_intel.agent.prompts import build_system
            pick = st.selectbox("Agent", list(S.by_id), key="cons_agent", format_func=lambda x: S.by_id[x].name)
            st.caption("Identity, goal and decisions come from the agent's own file; the working rules, answer format, "
                       "what to do when something is not found or not its job, and the examples are the same for every "
                       "agent. At each question the app adds the evidence, what the owner told us, the business rules, "
                       f"data health and the lessons from corrections ({len(_active(S.conn))} in use now).")
            st.code(build_system(S.by_id[pick]), language=None, wrap_lines=True)
        st.markdown("**Data contract: which data each agent needs**")
        streams = load_streams()
        table(pd.DataFrame([{"data": s.label, "connected": "yes" if k in have else "no",
                             **{t.name: ("needs" if k in t.streams else "") for t in S.templates.values()}}
                            for k, s in streams.items()]))
        st.markdown("**Connectors**")
        table(pd.DataFrame([dict(connector=c.label, status=c.status, in_use=name in S.client.connectors,
                                 provides=", ".join(c.streams)) for name, c in CONNECTORS.items()]))
    with tab_defs:
        st.caption("Rules are yours to set; definitions are built into the tested code and change only with a test. "
                   "Sign each one off so everyone knows who agreed it.")
        reg = register(S.conn)
        kpis = reg[reg["kind"] == "kpi"]
        agreed = int((~kpis["signed_off"].str.startswith("not") & ~kpis["signed_off"].str.contains("changed since")).sum())
        st.markdown(f"**KPIs: {agreed} of {len(kpis)} definitions agreed.** The Business page, the tiles and the agents "
                    "all use these definitions; until one is signed off, agents say so when they quote it.")
        kind = st.segmented_control("Show", ["KPIs", "Rules", "Other definitions"], default="KPIs", key="def_kind") or "KPIs"
        part = reg[reg["kind"] == {"KPIs": "kpi", "Rules": "rule", "Other definitions": "definition"}[kind]]
        if kind == "KPIs":
            show = part.assign(owner=part["owner"].map(lambda a: S.by_id[a].name if a in S.by_id else a))
            table(show[["group", "name", "meaning", "owner", "signed_off"]].rename(columns={"meaning": "definition"}))
        else:
            table(part[["name", "value", "meaning", "signed_off"]])
        if kind == "KPIs":
            with st.container(border=True):
                card_title("Sign off a whole group", "Use this with the client's finance head in the pilot kick-off")
                grp = st.selectbox("Group", list(dict.fromkeys(kpis["group"])), key="so_grp")
                if st.button(f"Sign off all KPIs in {grp}", disabled=not allowed("edit_rules"), key="so_grp_btn"):
                    from retail_intel.platform.definitions import sign_off_many
                    n_ = sign_off_many(S.conn, list(kpis.loc[kpis["group"] == grp, "name"]), who())
                    S.persist(); st.success(f"Signed off {n_} KPIs in {grp}."); st.rerun()
        c1, c2 = st.columns(2, gap="medium")
        with c1.container(border=True):
            card_title("Sign off")
            st.caption(f"Signed as {who()}")
            pick = st.selectbox("Rule or definition", list(reg["name"]), key="so_pick")
            if st.button("Sign off", type="primary", disabled=not allowed("edit_rules")):
                try:
                    sign_off(S.conn, pick, who()); S.persist(); st.success(f"Signed off: {pick}"); st.rerun()
                except ValueError as e:
                    st.error(str(e))
        with c2.container(border=True):
            card_title("Change a rule", "Logged with your name")
            key = st.selectbox("Rule", list(RULES), format_func=lambda k: RULES[k][0], key="cr_key")
            val = st.number_input(f"New value ({RULES[key][1]})", value=float(context(S.conn)[key]), key="cr_val")
            if st.button("Save rule", disabled=not allowed("edit_rules")):
                if True:
                    change_rule(S.conn, key, val, who()); S.persist()
                    st.success("Saved. Dashboards use it now; findings and order checks from the next daily refresh.")
        if db.table_exists(S.conn, "rule_changes"):
            ch = db.read(S.conn, "select * from rule_changes order by changed_at desc")
            if len(ch):
                st.markdown("**Rule change history**")
                table(ch)
    with tab_health:
        from retail_intel.platform import data_health
        dh = data_health.latest(S.conn)
        sm = data_health.summary(S.conn)
        st.caption("Checked after every data load: is each feed up to date, complete and the shape we expect? "
                   "Late or partial feeds make recent totals look lower than they are.")
        c = st.columns(3)
        c[0].metric("Feeds up to date", f"{sm['up_to_date']} of {sm['feeds'] - sm['not_connected']}")
        c[1].metric("Need a look", sm["problems"])
        c[2].metric("Not connected", sm["not_connected"])
        if len(dh):
            tone = {"good": "color:#1F7A4D;font-weight:600", "warn": "color:#B45309;font-weight:600",
                    "bad": "color:#B42318;font-weight:600", "": "color:#6B6A65"}
            show = dh[["feed", "status", "data_through", "days_behind", "last_day_rows", "normal_rows", "note"]].copy()
            tones = show["status"].map(lambda x: data_health.TONE.get(x, ""))
            sty = show.style.apply(lambda col: [tone[t] for t in tones] if col.name == "status" else [""] * len(col))
            st.dataframe(sty.format(precision=0, na_rep=""), hide_index=True, height=35 * (len(show) + 1) + 3,
                         column_config={"feed": "Feed", "status": "Status", "data_through": "Data through",
                                        "days_behind": "Days behind", "last_day_rows": "Rows, last day",
                                        "normal_rows": "Rows, usual day", "note": st.column_config.TextColumn("What it means", width="large")})
        st.markdown("**Data checks at load**")
        table(db.read(S.conn, "select check_name, severity, issue_count, detail from dq_issue order by severity"))
        rq = db.read(S.conn, "select * from sku_map where status <> 'accepted'")
        if rq.empty:
            st.success("All product codes across website, billing and warehouse are matched.")
        else:
            st.markdown("**Product matches waiting for a human decision**")
            table(rq)
        st.markdown("**How products were matched**")
        table(db.read(S.conn, "select system, method, status, count(*) as n from sku_map group by 1,2,3"))


def page_usage():
    page_header("Usage and history", "Every conversation, what people ask most, and what the AI costs.")
    if not allowed("see_costs"):
        st.info("Usage and AI spend are visible to approvers and admins.")
        return
    tab_conv, tab_q, tab_spend = st.tabs(["Conversations", "Questions asked", "Spend"])
    with tab_conv:
        _conversations()
    with tab_q:
        _questions()
    with tab_spend:
        _spend()


def _conversations():
    conn = S.conn
    if not db.table_exists(conn, "agent_messages"):
        st.caption("No conversations yet.")
        return
    cols = [r[1] for r in conn.execute("pragma table_info(agent_runs)")] if db.table_exists(conn, "agent_runs") else []
    sessions = db.read(conn, """select m.session_id, min(m.ts) as started, max(m.ts) as last, count(*) / 2 as questions,
                                 (select content from agent_messages f where f.session_id = m.session_id and f.role = 'user'
                                  order by f.rowid limit 1) as first_question
                                from agent_messages m group by m.session_id order by last desc limit 100""")
    if "agent" in cols:
        ag = db.read(conn, "select session_id, max(agent) as agent, sum(cost_usd) as cost_usd from agent_runs group by session_id")
        sessions = sessions.merge(ag, on="session_id", how="left")
    else:
        sessions["agent"], sessions["cost_usd"] = "analyst", None
    for _, sr in sessions.iterrows():
        who = agent_name(sr["agent"]) if sr["agent"] in S.by_id else "Analyst"
        cost = "" if pd.isna(sr["cost_usd"]) else f" · ${sr['cost_usd']:.3f}"
        with st.expander(f"{sr['first_question'][:80]}  ·  {who} · {sr['last'][:10]}{cost}"):
            for role, text in conn.execute("select role, content from agent_messages where session_id=? order by rowid",
                                           (sr["session_id"],)).fetchall():
                with st.chat_message(role, avatar=":material/person:" if role == "user" else ":material/insights:"):
                    st.markdown(text)
            if st.button("Continue this conversation", key=f"res_{sr['session_id']}", icon=":material/forum:"):
                msgs = conn.execute("select role, content from agent_messages where session_id=? order by rowid",
                                    (sr["session_id"],)).fetchall()
                st.session_state.chat = [(m[0], m[1]) for m in msgs]
                st.session_state.session_id = sr["session_id"]
                agent = sr["agent"] if sr["agent"] in S.by_id else st.session_state.ask_agent
                st.session_state.chat_agent = agent
                go("Ask an agent", ask_agent=agent)


def _questions():
    fams = load_families()
    log = question_log(S.conn, fams)
    summ = family_summary(log, fams)
    c = st.columns(4)
    c[0].metric("Questions asked", len(log))
    c[1].metric("Answered by certified tools", f"{100 * (1 - log['exploratory'].mean()):.0f}%" if len(log) else "-")
    c[2].metric("Question families", len(fams))
    c[3].metric("Waiting for client data", int(sum(f["status"] == "needs_data" for f in fams.values())))
    st.markdown("**By family**")
    table(summ[["label", "role", "status", "asked", "last_asked", "sample"]])
    st.markdown("**Long tail: exploratory or no family**")
    tail = log[log["exploratory"]] if len(log) else log
    if tail.empty:
        st.caption("Every question so far was answered by certified tools.")
    for i, (_, tr) in enumerate(tail.head(30).iterrows()):
        with st.expander(f"{tr['question'][:90]}  ·  {tr['ts'][:10]}"):
            fam = st.selectbox("Closest family", ["(new family)"] + list(fams), key=f"pf_{i}")
            note = st.text_input("What should the certified version do?", key=f"pn_{i}")
            if st.button("Ask for this to be certified", key=f"pb_{i}"):
                request_promotion(S.conn, tr["question"], "" if fam == "(new family)" else fam, note, "owner")
                S.persist(); st.success("Added to the list for the next build.")
    st.markdown("**Waiting for data: what to ask the client for**")
    table(pd.DataFrame([dict(family=f["label"], role=f["role"], needs=", ".join(f.get("needs", [])),
                             example=f["examples"][0]) for f in fams.values() if f["status"] == "needs_data"]))
    pr = promotions(S.conn)
    if len(pr):
        st.markdown("**Requested for certification**")
        table(pr)


def _spend():
    conn = S.conn
    if not db.table_exists(conn, "agent_runs"):
        st.caption("No questions asked yet.")
        return
    cols = [r[1] for r in conn.execute("pragma table_info(agent_runs)")]
    runs = db.read(conn, "select ts, " + ("agent, " if "agent" in cols else "'analyst' as agent, ")
                   + "question, intent, model, input_tokens, output_tokens, model_calls, cost_usd, latency_s "
                   "from agent_runs order by ts desc")
    runs["cost_usd"] = runs["cost_usd"].fillna(0)
    asked = runs[runs["model_calls"] > 0]
    c = st.columns(4)
    c[0].metric("Total AI spend", f"${runs['cost_usd'].sum():.2f}")
    c[1].metric("Questions", len(runs))
    c[2].metric("Average per AI answer", f"${asked['cost_usd'].mean():.3f}" if len(asked) else "-")
    c[3].metric("Answered without AI", f"{100 * (runs['model_calls'] == 0).mean():.0f}%")
    with st.container(border=True):
        card_title("Spend per day", "US dollars")
        st.bar_chart(runs.assign(day=runs["ts"].str[:10]).groupby("day")["cost_usd"].sum(), color=CHART[0], height=220)
    st.markdown("**Per agent**")
    table(runs.assign(agent=runs["agent"].map(lambda a: agent_name(a) if a in S.by_id else a))
          .groupby("agent").agg(questions=("question", "size"), cost_usd=("cost_usd", "sum"),
                                avg_seconds=("latency_s", "mean")).round(3).reset_index())
    with st.expander("Every question"):
        table(runs)
