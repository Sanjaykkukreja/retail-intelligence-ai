"""Decide this week: every open issue turned into one decision, with what it is worth over the next 30 days in
PROFIT and in CASH, ranked biggest profit first.

Why both: a markdown frees cash locked in stock but gives up a little margin; a purchase order protects sales but
uses cash; dispatching stuck orders protects both. An owner chooses differently when cash is tight.

Every figure is built from the data with a stated rule; where the rule needs an assumption (how many customers
cancel a stuck order, how much sooner a chased vendor delivers) it is named in `how`, so nobody mistakes an estimate
for a measurement. The result of each decision is judged later on its check date (ledger.py, Actions taken).
"""
from __future__ import annotations

import json
import math

import pandas as pd

from .. import db
from ..metrics.common import as_of as _as_of, shift

HORIZON = 30                 # days the effect is counted over
CANCEL_SHARE = 0.30          # ASSUMPTION: share of stuck-order customers who cancel and are refunded if nothing is done
CHASE_DAYS_SOONER = 7        # ASSUMPTION: a chased vendor delivers this many days sooner
RESTOCK_DAYS_SAVED = 14      # ASSUMPTION: acting today instead of waiting saves this many days out of stock (max)


def _gm(conn) -> float:
    """Gross margin share, last 28 days, all channels."""
    t = _as_of(conn)
    r = conn.execute("""select sum(net_revenue), sum(gross_margin) from fact_order_line
                        where recognized = 1 and order_date between ? and ?""", (shift(t, -27), t)).fetchone()
    return float(r[1]) / float(r[0]) if r and r[0] else 0.5


def _evidence(conn, key: str) -> dict:
    if not db.table_exists(conn, "findings"):
        return {}
    r = conn.execute("select evidence_json from findings where id like ? order by is_current desc, id desc limit 1",
                     (key + "%",)).fetchone()
    try:
        return json.loads(r[0]) if r and r[0] else {}
    except Exception:
        return {}


def _policy():
    from .catalog import load_client
    return load_client().policy_for


def effect(conn, issue: dict, gm: float, exclude: set | None = None) -> dict:
    """{decision, profit, cash, how} for one open issue. profit/cash None = not sized (say why in `how`)."""
    typ, key = issue["type"], issue["key"]
    v = float(issue["impact_inr"]) if issue.get("impact_inr") is not None and pd.notna(issue.get("impact_inr")) else None
    n = int(issue["latest_items"]) if issue.get("latest_items") is not None and pd.notna(issue.get("latest_items")) else None
    gmp = f"{100 * gm:.0f}%"
    if typ == "paid_not_dispatched" and v:
        return dict(decision=f"Get the {n or ''} stuck orders dispatched".replace("  ", " "),
                    profit=v * CANCEL_SHARE * gm, cash=v * CANCEL_SHARE,
                    how=f"{_inr(v)} of paid orders. If they stay stuck, assume {CANCEL_SHARE:.0%} of customers cancel "
                        f"and are refunded: cash kept = {CANCEL_SHARE:.0%} of the value, profit = that x gross margin {gmp}.")
    if typ == "dispatched_not_billed" and v:
        return dict(decision=f"Invoice the {n or ''} orders shipped without a bill".replace("  ", " "),
                    profit=v * gm, cash=v,
                    how=f"The goods have left. Until invoiced, {_inr(v)} of sales is not booked or collected: "
                        f"cash = the value, profit = value x gross margin {gmp}.")
    if typ == "channel_margin" and v:
        ch = _evidence(conn, key).get("channel", key.split(":")[-1])
        return dict(decision=f"Cut {ch} ads back to a break-even return", profit=v * HORIZON / 28, cash=v * HORIZON / 28,
                    how=f"{ch} lost {_inr(v)} after fees and ads in 28 days; ads are the cost that moved. Bringing ad "
                        f"spend back to break-even saves that loss over {HORIZON} days, in profit and in cash.")
    if typ == "discount_leakage" and v:
        return dict(decision=f"Stop discounts deeper than approved on {n or 'these'} SKUs before the next sale",
                    profit=v, cash=v,
                    how=f"The last sale gave away {_inr(v)} of margin below target without an approved offer; "
                        "the same at the next sale is avoided.")
    if typ == "stockout":
        ev = _evidence(conn, key)
        upd = float(ev.get("pre_event_units_per_day") or 0)
        price = (float(ev["est_lost_revenue"]) / float(ev["est_lost_units"])) if ev.get("est_lost_units") else 0
        if upd and price:
            return _stockout(conn, ev, upd, price, gm, gmp)
    if typ in ("low_stock", "reorder_at_risk"):
        from ..metrics.replenishment import reorder_plan
        try:
            plan = reorder_plan(conn, _policy())
        except Exception:
            plan = pd.DataFrame()
        if len(plan) and exclude:                     # products with their own stockout decision are not counted twice
            plan = plan[~plan["master_sku_id"].astype(str).isin(exclude)]
        risk = plan[plan["at_risk_before_arrival"] & plan["reorder_now"]] if len(plan) else plan
        if len(risk):
            gap = (pd.to_datetime(risk["arrives_if_ordered_today"]) - pd.to_datetime(risk["runs_out_on"])).dt.days.clip(lower=0)
            sales = float((risk["sales_at_stake_per_day"] / 1.18 * gap).sum())   # MRP incl. GST -> ex-GST
            order = float(risk["order_value"].sum())
            return dict(decision=f"Order now the {len(risk)} products that run out before new stock could land",
                        profit=sales * gm, cash=-order,
                        how=f"{len(risk)} products run out before an order placed today would arrive (vendor lead times); "
                            f"their days without stock x daily sales = {_inr(sales)} of sales; ordering today cuts that "
                            f"gap from the next order on: profit = sales x gross margin {gmp}. Cash: those draft purchase "
                            f"orders at cost, {_inr(order)}." + (f" ({k} have under a week of cover.)" if (k := _evidence(conn, key).get("skus")) else ""))
    if typ == "overdue_pos":
        from ..metrics.replenishment import overdue_purchase_orders
        try:
            od = overdue_purchase_orders(conn)
        except Exception:
            od = pd.DataFrame()
        if len(od):
            price = db.read(conn, "select master_sku_id, mrp from dim_product") if db.table_exists(conn, "dim_product") else pd.DataFrame()
            od = od.merge(price, on="master_sku_id", how="left") if len(price) else od.assign(mrp=0)
            sales = float((od["lost_units_per_day"].fillna(0) * od["mrp"].fillna(0) / 1.18).sum() * CHASE_DAYS_SOONER)
            return dict(decision=f"Chase the {len(od)} late purchase orders", profit=sales * gm if sales else 0.0, cash=0.0,
                        how=(f"Products out of stock while their PO is late lose {_inr(sales / CHASE_DAYS_SOONER)} of sales "
                             f"a day; assume chasing brings stock {CHASE_DAYS_SOONER} days sooner. No cash moves until "
                             "the goods arrive." if sales else "None of the late POs is for a product out of stock now: "
                             "no sales lost yet."))
    if typ == "aged_stock_markdowns":
        from ..metrics.margin import aged_stock_markdowns
        try:
            md = aged_stock_markdowns(conn, _policy())
        except Exception:
            md = pd.DataFrame()
        if len(md):
            cash = float(md["cash_released_at_cost"].sum())
            return dict(decision=f"Mark down {len(md)} aged SKUs", profit=0.0, cash=cash,
                        how=f"Frees {_inr(cash)} of cash at cost in {HORIZON} days. Profit about neutral: the discount "
                            "is paid for by units that would not have sold (margin floor kept).")
    words = {"unapproved_discounts": f"Call out the {n or ''} discounts nobody approved".replace("  ", " "),
             "complaints_on_stuck_orders": "Reply to the customers whose orders are stuck"}
    return dict(decision=words.get(typ, issue["title"]), profit=None, cash=None,
                how="Not sized in rupees yet." if v is None else f"Problem sized at {_inr(v)}; its fix is not sized.")


EXPEDITE_DAYS = 7            # ASSUMPTION: a supplier asked to bring an on-time order forward can save about a week
TOPUP_COVER_DAYS = 30        # an order on its way should cover at least this many days of sales after it lands


def _stockout(conn, ev: dict, upd: float, price: float, gm: float, gmp: str) -> dict:
    """A product out of stock: first look at what is already on its way (open purchase or production order, due date,
    late or not, how long it lasts), then size the one action that changes the outcome."""
    from ..metrics.replenishment import supply_status
    from .catalog import load_client
    sku, name = ev.get("master_sku_id"), ev.get("name", "this product")
    lost_day = upd * price
    cat = conn.execute("select category from dim_product where master_sku_id = ?", (sku,)).fetchone() \
        if db.table_exists(conn, "dim_product") else None
    pol = _policy()(cat[0] if cat else "")
    lead = int(pol["lead_time_days"])
    unit_cost = price * (1 - gm)
    s = supply_status(conn, sku, upd, vendors=load_client().directory.get("vendors", {}))
    sold = f"Sold {upd:.0f} a day ({_inr(lost_day)} of sales) before it ran out."
    if not s["has_po"]:
        days = min(lead, RESTOCK_DAYS_SAVED)
        own = (load_client().directory.get("vendors", {}).get(str(pol.get("vendor", "")), {}).get("supply") == "own_plant")
        verb = "Schedule a production run of" if own else "Order"
        return dict(decision=f"{verb} {name} today: nothing is on order",
                    profit=lost_day * days * gm, cash=-upd * HORIZON * unit_cost,
                    how=f"{sold} No open {'production' if own else 'purchase'} order for it. Ordering today instead of at "
                        f"the next weekly review saves up to {days} days out of stock (lead time {lead} days): profit = "
                        f"sales saved x gross margin {gmp}. Cash: {HORIZON} days of stock at cost.")
    who = s["vendor"] or "the supplier"
    kind = "production order" if s["supply"] == "own_plant" else "purchase order"
    cover = s["covers_days"]
    short = cover is not None and cover < TOPUP_COVER_DAYS
    topup_units = max(0.0, upd * TOPUP_COVER_DAYS - s["open_qty"]) if short else 0.0
    topup = (f" It brings {s['open_qty']:.0f} units, only {cover:.0f} days of sales: add about {topup_units:.0f} "
             f"units to it." if short else f" It brings {s['open_qty']:.0f} units ({cover:.0f} days of sales).")
    if s["days_late"] > 0:
        saved = CHASE_DAYS_SOONER
        decision = f"Chase {who}: {s['po_no']} for {name} is {s['days_late']} days late" + (" and too small" if short else "")
        when = f"{kind.capitalize()} {s['po_no']} from {who} was due {s['promised']} and is {s['days_late']} days late."
        assume = f"Assume chasing brings it {saved} days sooner."
    else:
        saved = min(EXPEDITE_DAYS, s["days_to_arrival"])
        decision = (f"Ask {who} to bring {s['po_no']} forward (due {s['promised']})" +
                    (" and add to it" if short else ""))
        when = f"{kind.capitalize()} {s['po_no']} from {who} is on time, due {s['promised']} ({s['days_to_arrival']} days away)."
        assume = f"Assume a part shipment or an earlier slot saves up to {saved} days."
    return dict(decision=decision, profit=lost_day * saved * gm, cash=-topup_units * (s["unit_cost"] or unit_cost),
                how=f"{sold} {when}{topup} {assume} Profit = sales saved x gross margin {gmp}."
                    + (f" Cash: the extra units at cost." if short else " No extra cash: the order is already placed."))


def _inr(x: float) -> str:
    from .dashboards import fmt_value
    return fmt_value(x, "inr")


def this_week(conn, agents, n: int = 5) -> pd.DataFrame:
    """Open issues as ranked decisions: profit over the next 30 days first, then cash."""
    from . import issues
    allis = issues.list_issues(conn, agents)
    if allis.empty:
        return pd.DataFrame()
    open_ = allis[allis["status"] == "open"]
    if open_.empty:
        return pd.DataFrame()
    gm = _gm(conn)
    out_now = {k.split(":", 1)[1] for k in open_["key"] if k.startswith("stockout:")}
    rows = []
    for _, r in open_.iterrows():
        e = effect(conn, r.to_dict(), gm, out_now)
        rows.append(dict(key=r["key"], type=r["type"], owner=r["owner"], owner_name=r["owner_name"],
                         critical=bool(r.get("critical")), title=r["title"], **e))
    df = pd.DataFrame(rows)
    df["_p"] = df["profit"].fillna(-math.inf)
    df["_c"] = df["cash"].fillna(-math.inf)
    df = df.sort_values(["_p", "_c"], ascending=False).drop(columns=["_p", "_c"]).reset_index(drop=True)
    df.insert(0, "rank", range(1, len(df) + 1))
    for c in ("profit", "cash"):
        df[c] = df[c].map(lambda x: None if x is None or (isinstance(x, float) and math.isnan(x)) else round(float(x)))
    return df.head(n) if n else df
