"""The seven pages. Shared objects (database connection, client, agents, history store) are set by the main app in S.

Overview   Control tower | Ask an agent
Work       Role dashboards | Decisions | Trends and stock
Admin      Agents and data | Usage and history
"""
from __future__ import annotations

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

S = SimpleNamespace()        # conn, today, client, templates, agents, by_id, persist, briefing, db_path, pages


# ------------------------------------------------------------------------------------------------ shared pieces
def go(page: str, **state):
    """Jump to another page, optionally choosing an agent there."""
    for k, v in state.items():
        st.session_state[k] = v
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


def run_routines():
    from retail_intel.platform import scheduler
    log = scheduler.run_routine(S.conn, S.client, S.agents, "manual", "app")["log"]
    S.persist()
    return log[log["new"]] if len(log) else log


def table(df: pd.DataFrame, **kw):
    st.dataframe(df, hide_index=True, **kw)          # tables stretch to the page width by default


# ------------------------------------------------------------------------------------------------ Overview
HOME_CSS = """<style>
.ri-tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;margin:4px 0 8px}
.ri-tile{background:#FFFFFF;border:1px solid #E6E4DE;border-radius:14px;padding:14px 16px;display:flex;flex-direction:column;gap:4px}
.ri-tile .l{font-size:.78rem;color:#6B6A65;line-height:1.3}
.ri-tile .v{font-size:1.45rem;font-weight:600;color:#1A1A18}
.ri-tile .n{font-size:.76rem;color:#6B6A65}
.ri-tile .n.good{color:#1F7A4D;font-weight:600}.ri-tile .n.bad{color:#B42318;font-weight:600}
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


def _decide_item(item, ok: bool):
    if item["kind"] == "rec":
        decide(S.conn, item["id"], ok, "from Today", by=who())
    elif ok:
        ae.approve(S.conn, item["id"], who(), "from Today")
    else:
        ae.reject(S.conn, item["id"], who(), "from Today")
    S.persist()
    st.rerun()


def _edit_tiles():
    from retail_intel.platform import home
    choices = home.tile_choices()
    with st.popover("Edit tiles", icon=":material/tune:"):
        st.caption(f"Pick up to {home.MAX_TILES} numbers for the top of this page. A removed tile only leaves this page: "
                   "the agents still raise the problem under Needs you.")
        picked = st.multiselect("Your tiles", list(choices), default=home.get_tiles(S.conn, who()), format_func=choices.get,
                                max_selections=home.MAX_TILES, key="tiles_pick", label_visibility="collapsed")
        c1, c2 = st.columns(2)
        if c1.button("Save", type="primary", key="tiles_save"):
            home.set_tiles(S.conn, picked, who()); S.persist(); st.rerun()
        if c2.button("Reset to default", key="tiles_reset"):
            home.set_tiles(S.conn, None, who()); S.persist(); st.session_state.pop("tiles_pick", None); st.rerun()


def page_control_tower():
    from retail_intel.platform import home
    from style import esc
    st.markdown(HOME_CSS, unsafe_allow_html=True)
    page_header("Today", f"Data through {S.today}.", eyebrow=S.client.name)

    # 1. the owner's numbers
    head_l, head_r = st.columns([3, 1.2])
    head_l.markdown('<div class="ri-label">Your numbers</div>', unsafe_allow_html=True)
    with head_r:
        _edit_tiles()
    st.markdown(_tiles_html(home.tiles(S.conn, S.agents, who())), unsafe_allow_html=True)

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

    # 3. what needs a decision
    items = home.needs_you(S.conn, S.agents, n=0)
    st.subheader("Needs you")
    total = sum(i["impact"] or 0 for i in items)
    st.caption(f"{len(items)} waiting · about {home.fmt_inr(total)} at stake" if items else "Nothing waiting. You are up to date.")
    for i, it in enumerate(items[:4]):
        with st.container(border=True):
            a, b = st.columns([3, 1])
            a.markdown(f'<div class="ri-label" style="margin:0">{esc(it["agent"])}</div>'
                       f'<div style="font-weight:600;font-size:1.02rem;line-height:1.35">{esc(it["title"])}</div>',
                       unsafe_allow_html=True)
            if it["impact"]:
                b.markdown(f'<div style="text-align:right;font-weight:700">{home.fmt_inr(it["impact"])}</div>',
                           unsafe_allow_html=True)
            st.caption(it["detail"])
            c1, c2, c3 = st.columns(3)
            if c1.button("Approve" if it["kind"] == "rec" else "Approve and send", key=f"ny_ok_{it['kind']}{it['id']}",
                         type="primary", width="stretch", disabled=not allowed("approve")):
                _decide_item(it, True)
            if c2.button("Reject", key=f"ny_no_{it['kind']}{it['id']}", width="stretch", disabled=not allowed("approve")):
                _decide_item(it, False)
            if c3.button("Details", key=f"ny_d_{it['kind']}{it['id']}", width="stretch"):
                go("Decisions")
    if len(items) > 4 and st.button(f"See all {len(items)} decisions", key="ny_all"):
        go("Decisions")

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
        c1, c2 = st.columns([3, 1.3])
        c1.caption(f"{len(cases.list_cases(S.conn, status='open'))} open hand-overs between agents")
        if c2.button("Run agent routines", icon=":material/play_arrow:", key="ct_run", disabled=not allowed("run_routines")):
            new = run_routines()
            st.success(f"{len(new)} new hand-overs and actions." if len(new) else "Nothing new: the team is up to date.")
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
        typed = st.chat_input(f"Ask the {t.name}...")
        q = typed or q or st.session_state.pop("ask_prefill", None)
        if q:
            st.session_state.chat.append(("user", q))
            with st.chat_message("user", avatar=":material/person:"):
                st.markdown(q)
            with st.chat_message("assistant", avatar=":material/insights:"):
                with st.spinner("Checking the data..."):
                    r = Agent.from_env(S.db_path, template=t).ask(q, st.session_state.session_id)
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
                            ([f"prepared {len(r.actions_proposed)} action(s) waiting for your approval in Decisions"]
                             if r.actions_proposed else [])
                if team_bits:
                    st.info("Team work: " + "; ".join(team_bits) + ".")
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
    top = st.columns(1 + len(d["guardrails"]))
    if d["north_star"]:
        kpi(top[0], d["north_star"], "North star: the number this agent is judged on")
    for c, k in zip(top[1:], d["guardrails"]):
        kpi(c, k, "Guardrail: must not get worse while the north star improves")
    if d["kpis"]:
        for c, k in zip(st.columns(len(d["kpis"])), d["kpis"]):
            kpi(c, k)
    inbox = cases.list_cases(S.conn, to_agent=t.id)
    mine = ae.list_actions(S.conn, agent=t.id)
    open_in = int(inbox["status"].isin(["open", "accepted"]).sum()) if len(inbox) else 0
    tab_inbox, tab_dec, tab_data, tab_about = st.tabs([f"Inbox ({open_in})", "Decisions", "Details", "How it is judged"])
    with tab_inbox:
        st.markdown("**Handed to this agent**")
        case_list(inbox, f"ri_{t.id}_", empty="Nothing handed to this agent.")
        st.markdown("**Handed by this agent**")
        case_list(cases.list_cases(S.conn, from_agent=t.id), f"ro_{t.id}_", empty="It has not handed anything over.")
        st.markdown("**Actions it prepared**")
        action_list(mine, f"ra_{t.id}_", empty="No actions prepared.")
    with tab_dec:
        sc = d["scorecard"]
        c = st.columns(4)
        c[0].metric("Waiting", sc["proposed"], help=f"Worth about {fmt_value(sc['rupees_waiting'], 'inr')}")
        c[1].metric("Approved", sc["approved"])
        c[2].metric("Done", sc["done"])
        c[3].metric("Advice accepted", "-" if sc["acceptance_pct"] is None else f"{sc['acceptance_pct']:.0f}%")
        rec_list(d["recommendations"][d["recommendations"]["status"].isin(["proposed", "approved"])], f"rd_{t.id}_")
        if "*" in t.finding_types:
            st.caption("The Chief of staff answers for every role, so this shows all decisions; each one names the role that owns it.")
    with tab_data:
        for tb in d["tables"]:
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
    """What was approved in a period, the lift expected at the time, and whether the result can be judged yet."""
    from retail_intel.platform import ledger
    ledger.backfill(S.conn, S.client, S.agents)
    days = st.segmented_control("Approved in the last", [7, 30, 90], default=7, format_func=lambda d: f"{d} days",
                                key="dr_days") or 7
    sm = ledger.summary(S.conn, days)
    c1, c2, c3 = st.columns(3)
    c1.metric("Decisions approved", sm["approved"])
    c2.metric("Expected effect", fmt_value(sm["expected_inr"], "inr"))
    c3.metric("Results due next 7 days", sm["due_next_7_days"])
    st.caption("Results take time: a PO lands weeks later, a markdown runs a month. Each decision is judged on its own "
               "review date, against the KPI value on the day you approved it. All dates are data dates.")
    rows = sm["rows"]
    if rows.empty:
        st.caption("Nothing approved in this period.")
        return
    for _, r in rows.iterrows():
        tone = {"improved": ":green[Improved]", "worse": ":red[Worse]", "no change": ":gray[No change]"}.get(
            r["status"], f":orange[{r['status'][:1].upper() + r['status'][1:]}]")
        with st.container(border=True):
            st.markdown(f"**{r['title']}**  \n{tone} · {agent_name(r['agent'])} · approved {str(r['approved_at'])[:10]}")
            exp = fmt_value(r["expected_inr"], "inr") if pd.notna(r["expected_inr"]) else "-"
            st.caption(f"Expected: {r['expected_text'][:220]} ({exp})")
            if r["kpi"]:
                base = fmt_value(r["baseline"], "inr" if "value" in r["kpi"] or "sales" in r["kpi"] or "cost" in r["kpi"] else "count") \
                    if pd.notna(r["baseline"]) else "-"
                now = fmt_value(r["now"], "inr" if "value" in r["kpi"] or "sales" in r["kpi"] or "cost" in r["kpi"] else "count") \
                    if r["now"] is not None and pd.notna(r["now"]) else "-"
                st.caption(f"Watching: {r['kpi_label']} · {base} on {r['data_as_of']} → {now} now · judge on {r['review_on']}")


def page_decisions():
    page_header("Decisions", "What the agents recommend, what you decided, and what came of it. Findings explain "
                "each issue in rupees and ask you what only you can know.")
    allr = recommendations_by_agent(S.conn, S.agents)
    waiting = ae.list_actions(S.conn, "proposed")
    tab_appr, tab_wait, tab_review, tab_cases, tab_sent, tab_all, tab_find = st.tabs(
        [f"Approvals ({len(waiting)})", "Recommendations", "What we decided", "Hand-overs", "Sent", "All decisions",
         "Findings and questions"])
    with tab_review:
        decisions_review()
    with tab_appr:
        st.caption("Emails, hand-offs to departments, draft PO files and vendor notes the agents prepared. Nothing "
                   "leaves until you approve. Without an email account set up, approved emails go to the outbox (Sent tab).")
        c1, _ = st.columns([1.4, 3])
        if c1.button("Run agent routines now", icon=":material/play_arrow:", key="dec_run", disabled=not allowed("run_routines")):
            new = run_routines()
            st.success(f"{len(new)} new hand-overs and actions." if len(new) else "Nothing new.")
            st.rerun()
        action_list(waiting, "ap_")
    with tab_cases:
        st.caption("Work one agent handed to another, with its full history.")
        case_list(cases.list_cases(S.conn), "cs_")
    with tab_sent:
        action_list(ae.list_actions(S.conn)[lambda d: d["status"].isin(["sent", "failed", "rejected"])], "st_",
                    empty="Nothing sent yet.")
    with tab_wait:
        rec_list(list_recommendations(S.conn, "proposed").merge(allr[["id", "agent"]], on="id", how="left"), "dw_")
    with tab_all:
        c1, c2 = st.columns([2, 1])
        status = c1.selectbox("Show", ["approved", "done", "rejected", "expired", "all"])
        if c2.button("Check outcomes now", icon=":material/refresh:"):
            check_outcomes(S.conn); S.persist()
        rec_list(list_recommendations(S.conn, None if status == "all" else status)
                 .merge(allr[["id", "agent"]], on="id", how="left"), "da_", empty="Nothing here.")
    with tab_find:
        only_current = st.toggle("Only current issues", value=True)
        f = db.read(S.conn, "select * from findings " + ("where is_current = 1 " if only_current else "") +
                    "order by case severity when 'high' then 0 when 'medium' then 1 else 2 end, est_impact_inr desc")
        q = db.read(S.conn, "select * from questions").set_index("finding_id")
        for _, r in f.iterrows():
            impact = f" · {fmt_value(r['est_impact_inr'], 'inr')}" if pd.notna(r["est_impact_inr"]) else ""
            with st.expander(f"{severity_label(r['severity'])}  {r['title']}{impact}"):
                st.markdown(f"**Suggested action:** {r['action']}")
                st.caption(f"How it was estimated: {r['calc']}")
                if r["id"] in q.index:
                    row = q.loc[r["id"]]
                    st.markdown(f"**Question for you:** {row['question']}")
                    if row["status"] == "answered":
                        st.success(f"Your answer: {row['answer']}")
                    else:
                        ans = st.text_input("Your answer", key=f"a_{r['id']}")
                        if st.button("Save answer", key=f"b_{r['id']}", disabled=not allowed("answer")) and ans.strip():
                            answer_question(S.conn, r["id"], ans.strip()); S.persist(); st.rerun()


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


# ------------------------------------------------------------------------------------------------ Admin
def people_and_access():
    """Members of this company, their roles, and how sign-in is set up."""
    from retail_intel.platform import access
    mode_text = {"sso": "Google sign-in: only the people below (and ADMIN_EMAILS) can enter.",
                 "password": "Shared app password: everyone with the password is one 'shared login' "
                             f"({access.shared_user()['role']}). Set up Google sign-in to name each person.",
                 "open": "Open demo: anyone with the link is an admin. Set APP_PASSWORD or Google sign-in in Secrets."}
    st.markdown(f"**Sign-in:** {mode_text.get(getattr(S, 'auth_mode', 'open'), '')}  \n**You:** {who()} ({S.user['role'] if getattr(S, 'user', None) else '-'})")
    table(pd.DataFrame([dict(role=r, can=", ".join(access.PERMISSIONS[p] for p in ps if p != "view"), meaning=access.ROLE_HELP[r])
                        for r, ps in access.ROLES.items()]))
    m = access.members(S.conn)
    if len(m):
        table(m.assign(active=m["active"].map({1: "yes", 0: "no"})))
    if not allowed("manage_members"):
        st.caption("Only admins can add people or change roles.")
        return
    with st.form("member_add", clear_on_submit=True):
        c1, c2, c3 = st.columns([2, 1.4, 1])
        email = c1.text_input("Email")
        name = c2.text_input("Name")
        role = c3.selectbox("Role", list(access.ROLES), index=1)
        if st.form_submit_button("Add or update", type="primary"):
            try:
                access.add_member(S.conn, email, role, name, by=who()); S.persist(); st.success("Saved."); st.rerun()
            except ValueError as e:
                st.error(str(e))
    if len(m):
        c1, c2 = st.columns([2, 1])
        pick = c1.selectbox("Remove access for", list(m[m["active"] == 1]["email"]), key="mem_off")
        if c2.button("Remove access", key="mem_off_b") and pick:
            try:
                access.set_active(S.conn, pick, False, by=who()); S.persist(); st.rerun()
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


def page_setup():
    page_header("Agents and data", "Which agents run and what data they need, the rules behind every number, "
                "and whether the data can be trusted.")
    tab_agents, tab_sched, tab_people, tab_defs, tab_health = st.tabs(
        ["Agent catalog", "Schedule", "People and access", "Definitions", "Data health"])
    with tab_people:
        people_and_access()
    with tab_sched:
        schedule_settings()
    with tab_agents:
        have = available_streams(S.client)
        rows = []
        for t in S.templates.values():
            rd = readiness(t, S.client)
            rows.append(dict(agent=t.name, role=t.role, status="running" if rd["ready"] and rd["enabled"] else
                             ("switched off" if rd["ready"] else rd["reason"]), autonomy=t.autonomy_label,
                             judged_on=t.north_star or "-", problems="; ".join(validate(t)) or "-"))
        table(pd.DataFrame(rows))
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
        table(reg[["kind", "name", "value", "meaning", "signed_off"]])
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
