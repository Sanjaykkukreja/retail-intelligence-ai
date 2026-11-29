"""The home page ("Today"), as data: the owner's six tiles, the story, what needs a decision, what is coming, and where
growth comes from. No AI here: every sentence is built from tested checks, so it costs nothing, reads the same way
every morning and cannot invent a number. The Streamlit page only lays this out.

Tiles are the owner's choice (any registered KPI, up to six), saved in ui_prefs so they survive restarts. Removing a
tile hides the number only; the agents still raise the problem in "Needs you".
"""
from __future__ import annotations

import json

import pandas as pd

from .. import db
from .dashboards import fmt_value, kpi_values, recommendations_by_agent
from .registry import KPIS, load_plugins

MAX_TILES = 6
DEFAULT_TILES = ["net_revenue_28d", "lfl_growth_28d_pct", "mtd_margin_pct", "ebitda_pct_28d", "rupees_at_stake",
                 "stockout_lost_sales"]
NO_PNL_SWAP = {"ebitda_pct_28d": "tickets_over_sla"}     # without ad spend and fixed costs, show this instead
BUSINESS_TILES = {"ebitda_pct_28d", "cm2_pct_28d", "marketing_roas_28d", "repeat_order_pct_28d", "new_customers_28d"}


# ------------------------------------------------------------------------------------------------ tiles
def _ensure_prefs(conn) -> None:
    conn.execute("create table if not exists ui_prefs (key text primary key, value text)")


def _tile_key(user: str = "") -> str:
    return f"tiles:{user}" if user else "tiles"


def get_tiles(conn, user: str = "") -> list[str]:
    """Each person's own tiles; someone who has not chosen sees the company's (or the default six)."""
    load_plugins()
    _ensure_prefs(conn)
    r = (conn.execute("select value from ui_prefs where key = ?", (_tile_key(user),)).fetchone()
         or conn.execute("select value from ui_prefs where key = 'tiles'").fetchone())
    if r:
        names = json.loads(r[0])
    else:
        from .. import db
        full = db.table_exists(conn, "fact_opex") and db.table_exists(conn, "fact_ad_spend")
        names = [n if full else NO_PNL_SWAP.get(n, n) for n in DEFAULT_TILES]
    return [n for n in names if n in KPIS.names()][:MAX_TILES] or DEFAULT_TILES


def set_tiles(conn, names: list[str] | None, user: str = "") -> list[str]:
    """Save the owner's tiles (None = back to the default six). Unknown KPIs are dropped; at most six."""
    load_plugins()
    _ensure_prefs(conn)
    if names is None:
        conn.execute("delete from ui_prefs where key = ?", (_tile_key(user),))
    else:
        names = list(dict.fromkeys(n for n in names if n in KPIS.names()))[:MAX_TILES]
        conn.execute("insert or replace into ui_prefs values (?, ?)", (_tile_key(user), json.dumps(names)))
    conn.commit()
    return get_tiles(conn, user)


def tile_owner(name: str, agents) -> str:
    for t in agents:
        if t.north_star == name:
            return t.name
    for t in agents:
        if name in t.kpis or name in t.guardrails:
            return t.name
    return ""


ISSUE_TILES = {"open_decisions", "rupees_at_stake", "high_findings"}


def tile_target(name: str, agents, here: str | None = None, label: str = "") -> tuple[str, dict, str]:
    """Where a tile leads, and the link text. Issue counts open the waiting issues (for this role on a role page);
    a number owned by another role opens that role; a role's own number opens a question to its agent."""
    if name in BUSINESS_TILES:
        return "Business", {}, "Open P&L"
    if name in ISSUE_TILES:
        state = {"iss_view": "Open", "iss_role": "All roles"}
        here_t = next((t for t in agents if t.id == here), None)
        if here_t is not None and "*" not in here_t.finding_types:
            state["iss_role"] = here
        return "Decisions", state, "See issues"
    specialist = next((t.id for t in agents if t.north_star == name and "*" not in t.finding_types), None) or \
        next((t.id for t in agents if name in t.kpis and "*" not in t.finding_types), None)
    owner = specialist or next((t.id for t in agents if name in t.kpis or t.north_star == name), None) \
        or (agents[0].id if agents else "")
    if here and owner == here:
        return "Ask an agent", {"ask_agent": here, "ask_prefill": f"What is driving '{label or name}' and what should we do?"}, "Ask why"
    return "Role dashboards", {"dash_agent": owner}, "Open"


def tiles(conn, agents, user: str = "") -> list[dict]:
    """Each tile: label, value text, a one-line 'so what' note and its tone (good / bad / '')."""
    from ..metrics.common import context
    target = float(context(conn).get("monthly_margin_target_pct", 55))
    out = []
    for k in kpi_values(conn, get_tiles(conn, user)):
        v, note, tone = k["value"], tile_owner(k["name"], agents), ""
        if v is not None and k["name"] == "mtd_margin_pct":
            gap = float(v) - target
            note, tone = (f"{abs(gap):.1f} pts {'above' if gap >= 0 else 'under'} the {target:.0f}% target",
                          "good" if gap >= 0 else "bad")
        elif v is not None and k["name"] in ("ebitda_pct_28d", "cm2_pct_28d"):
            note, tone = ("of net sales, after all costs" if k["name"] == "ebitda_pct_28d" else "after fees and ads",
                          "good" if float(v) >= 0 else "bad")
        elif v is not None and k["unit"] == "pct" and "growth" in k["name"]:
            note = ("festive and sale days left out" if "lfl" in k["name"] else "same dates last year")
            tone = "good" if float(v) > 0 else "bad"
            k["text"] = f"{float(v):+.1f}%"
        page, state, link = tile_target(k["name"], agents, label=k["label"])
        out.append(dict(name=k["name"], label=k["label"], text=k["text"], note=note, tone=tone, error=k["error"],
                        page=page, state=state, link=link))
    return out


def tile_choices() -> dict[str, str]:
    load_plugins()
    return {n: KPIS.get(n).label for n in KPIS.names()}


# ------------------------------------------------------------------------------------------------ needs you
def needs_you(conn, agents, n: int = 4) -> list[dict]:
    """Decisions waiting, biggest first: recommendations (with rupee impact) and prepared actions."""
    from . import action_engine as ae
    names = {t.id: t.name for t in agents}
    items = []
    recs = recommendations_by_agent(conn, agents)
    for _, r in recs[recs["status"] == "proposed"].iterrows():
        items.append(dict(kind="rec", id=int(r["id"]), agent=names.get(r["agent"], ""), title=r["title"],
                          detail=r["action"], impact=float(r["est_impact_inr"]) if pd.notna(r["est_impact_inr"]) else 0.0))
    acts = ae.list_actions(conn, "proposed")
    for _, a in acts.iterrows():
        items.append(dict(kind="action", id=int(a["id"]), agent=names.get(a["agent"], a["agent"]), title=a["subject"],
                          detail=f"Goes to {a['to_name']} after you approve" + (f" · {int(a['items'])} items" if a["items"] else ""),
                          impact=None))
    items.sort(key=lambda x: (x["impact"] is None, -(x["impact"] or 0)))
    return items[:n] if n else items


# ------------------------------------------------------------------------------------------------ the story
def _safe(fn, default=None):
    try:
        return fn()
    except Exception:                                   # one failing check must not blank the home page
        return default


def story(conn, client, agents, review: dict | None = None) -> dict:
    """Two or three sentences in the Chief of staff's voice, each part tied to a check. Returns the sentences as
    segments (text, tone) so the page can colour them, plus follow-up questions to ask an agent."""
    from ..metrics import business_review as br
    from ..metrics.margin import month_margin
    from . import action_engine as ae, cases
    rev = review if review is not None else _safe(lambda: br.business_review(conn, client), {})
    mm = rev.get("month_margin") or _safe(lambda: month_margin(conn), {}) or {}
    seg: list[tuple[str, str]] = []
    follow: list[tuple[str, str]] = []                  # (question, agent id)
    l28 = rev.get("last_28_days") or {}
    lfl, yoy = l28.get("like_for_like_pct"), l28.get("yoy_pct")
    if lfl is not None:
        word = "up" if lfl >= 0 else "down"
        seg += [("Sales are ", ""), (f"{word} {abs(lfl):.0f}% like for like", "good" if lfl >= 0 else "bad"),
                (" against last year" + (f" ({yoy:+.0f}% on the calendar, festive days included)" if yoy is not None
                                          and abs(yoy - lfl) >= 5 else "") + ". ", "")]
        follow.append(("Are we growing versus last year?", "chief_of_staff"))
    if mm:
        if mm.get("on_track"):
            seg += [("Margin is on track for the ", ""), (f"{mm['margin_target_pct']:.0f}% target", "good"), (". ", "")]
        else:
            seg += [("The month will land ", ""), (f"Rs {mm['projected_gap_to_target_inr']:,.0f} short", "bad"),
                    (f" of the {mm['margin_target_pct']:.0f}% margin target", "")]
            unapp = mm.get("unapproved_discount_shortfall_mtd_inr") or 0
            seg += [("; discounts nobody approved explain all of it. " if unapp >= mm["projected_gap_to_target_inr"]
                     else f"; unapproved discounts explain Rs {unapp:,.0f} of it. ", "")]
            follow.append(("Are we on track for this month's margin target?", "margin_control"))
    declining = rev.get("declining") or []
    growing = rev.get("growing") or []
    if declining or growing:
        if growing:
            seg += [(f"{', '.join(growing[:3])} {'is' if len(growing) == 1 else 'are'} growing", "good")]
        if declining:
            seg += [("; " if growing else "", ""), (f"{' and '.join(declining)} {'is' if len(declining) == 1 else 'are'} shrinking", "bad")]
            follow.append((f"Why is {declining[0]} declining and how healthy is it?", "chief_of_staff"))
        seg += [(". ", "")]
    from .. import db as _db
    if _db.table_exists(conn, "fact_opex") and _db.table_exists(conn, "fact_ad_spend"):   # the P&L in one sentence
        from ..metrics import pnl
        from ..metrics.common import as_of, shift
        t = as_of(conn)
        ps = _safe(lambda: pnl.summary(conn, shift(t, -27), t, client), {}) or {}
        ce = _safe(lambda: pnl.channel_economics(conn, shift(t, -27), t, client), pd.DataFrame())
        if "ebitda_pct" in ps:
            e = ps["ebitda_pct"]
            seg += [("After all costs the business is ", ""),
                    (f"{'making' if e >= 0 else 'losing'} {abs(e):.1f}% of sales", "good" if e >= 0 else "bad")]
            losers = list(ce[ce["cm2_pct"] < -2]["channel"]) if len(ce) else []
            seg += [(f"; {' and '.join(losers)} lose{'s' if len(losers) == 1 else ''} money after fees and ads"
                     if losers else "", "bad" if losers else ""), (". ", "")]
            follow.append(("Are we making money, and which channel loses money?", "chief_of_staff"))
    from . import issues
    _all = issues.list_issues(conn, agents)
    waiting = list(_all[_all["status"] == "open"]["key"]) if len(_all) else []
    due = int(_all["reminder_due"].astype(bool).sum()) if len(_all) else 0
    crit = int((_all["status"].eq("open") & _all["critical"]).sum()) if len(_all) else 0
    if waiting:
        seg += [(f"{len(waiting)} issue{'s' if len(waiting) != 1 else ''}", "accent"),
                (" need action" if len(waiting) != 1 else " needs action", ""),
                ((f", {crit} critical" if crit else "") + (f"; {due} reminder{'s' if due != 1 else ''} due." if due else "."), "")]
    else:
        seg += [("Nothing is open." + (f" {due} reminder(s) due." if due else ""), "good")]
    follow.append(("What should I focus on this week?", "chief_of_staff"))
    return dict(segments=seg, follow_ups=follow[:3], review=rev)


# ------------------------------------------------------------------------------------------------ looking ahead
def ahead(conn, client, review: dict | None = None) -> dict:
    """Forward-looking signals: month-end margin, what runs out before new stock lands, late vendors, aged stock."""
    from ..metrics.margin import aged_stock_markdowns, month_margin
    from . import action_engine as ae
    mm = (review or {}).get("month_margin") or _safe(lambda: month_margin(conn), {})
    runs, _ = _safe(lambda: ae.worklist_rows(conn, client, "reorder_at_risk"), (pd.DataFrame(), None))
    late, _ = _safe(lambda: ae.worklist_rows(conn, client, "overdue_pos"), (pd.DataFrame(), None))
    aged = _safe(lambda: aged_stock_markdowns(conn, client.policy_for), pd.DataFrame())
    if len(runs):
        runs = runs.sort_values("runs_out_on").head(5)[["name", "runs_out_on", "arrives_if_ordered_today",
                                                        "sales_at_stake_per_day"]]
    if len(late):
        late = late.sort_values("days_late", ascending=False)[["po_no", "vendor_name", "name", "days_late", "out_of_stock_now"]]
    return dict(month_margin=mm, runs_out=runs, late_pos=late,
                aged_value=float(aged["stock_value_at_cost"].sum()) if len(aged) else 0.0,
                aged_skus=len(aged), aged_top_category=(aged.groupby("category")["stock_value_at_cost"].sum().idxmax()
                                                         if len(aged) else ""))


def growth_map(review: dict) -> pd.DataFrame:
    """Category points for the growth vs margin chart."""
    c = review.get("categories")
    if c is None or len(c) == 0:
        return pd.DataFrame()
    return c[["category", "sales_28d", "like_for_like_pct", "margin_pct", "margin_vs_target_pp", "verdict",
              "days_of_cover", "challenges"]].copy()


def fmt_inr(v) -> str:
    return fmt_value(v, "inr")
