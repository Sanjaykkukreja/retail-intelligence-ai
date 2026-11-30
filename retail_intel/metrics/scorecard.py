"""The KPI scorecard: every business number, in groups, for any period and the period before it.

Two kinds of KPI:
    period  computed for the chosen dates (sales, profit, channels, customers, website, operations), compared with
            the period just before it of the same length (a full month with the month before, month to date with
            the same days of last month)
    now     a position today (stuck orders, stock, open issues): the dashboard KPIs from kpis/, shown as they stand

Which KPIs a person sees, and which six sit as tiles on top, is their own choice (saved in ui_prefs).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

import pandas as pd

from .. import db
from .common import context, shift

GROUPS = ["Sales", "Profit (P&L)", "Channels", "Customers", "Website", "Operations", "Right now"]
MAX_TILES = 6
DEFAULT_TILES = ["net_revenue", "gross_margin_pct", "cm2_pct", "ebitda_pct", "repeat_order_pct", "conversion_pct"]
PERIODS = ["Last 28 days", "Month to date", "Last full month", "Last 3 full months", "Last 12 months"]
CHANNELS = {"website": "Website", "amazon": "Amazon", "nykaa": "Nykaa", "flipkart": "Flipkart",
            "quick_commerce": "Quick commerce"}
SITE = "coalesce(channel, 'website') = 'website'"


@dataclass(frozen=True)
class Metric:
    name: str
    group: str
    label: str
    unit: str                # inr | pct | count | x | hours
    better: str              # up | down | "" (neither: a spend, a share)
    fn: Callable | None = None
    kind: str = "period"     # period | now
    definition: str = ""     # what exactly is counted, in plain words (signed off by the client)
    owner: str = ""          # the agent (role) answerable for it


# What each KPI means. One place: the Business page, the Definitions tab and the agents all read these.
DEFINITIONS = {
    "net_revenue": "Sales ex-GST after discounts, minus refunds, on paid orders that were not returned to origin; all channels.",
    "gross_sales": "Units sold x MRP, before any discount; ex-GST; all channels.",
    "orders": "Website orders counted one by one, plus the orders each marketplace reports in its settlement.",
    "units": "Units on recognised sales lines, all channels.",
    "aov": "Net sales before refunds / orders.",
    "discount_pct": "Discount / sales at MRP, all channels.",
    "returns": "Refunds paid in the period, ex-GST, by refund date.",
    "return_rate_pct": "Refunds / (net revenue + refunds).",
    "gross_margin_pct": "(Net revenue - cost of goods sold) / net revenue. Cost = landed cost of the batch shipped.",
    "gross_margin": "Net revenue - cost of goods sold.",
    "cost_to_serve_pct": "Channel commission and fees + shipping + payment gateway and COD fees + packaging, / net revenue. "
                         "Rates from the client's rate card.",
    "cm1_pct": "Gross margin - cost to serve, / net revenue.",
    "marketing": "Ad spend on every platform plus influencer spend, by spend date.",
    "marketing_pct": "Marketing / net revenue.",
    "roas": "Net revenue / marketing (influencers split across channels by sales).",
    "cm2_pct": "CM1 - marketing, / net revenue.",
    "fixed_costs": "Salaries, rent and warehouse, tech, agency and admin from the monthly cost file, pro-rated by day.",
    "ebitda": "CM2 in rupees - fixed costs.",
    "ebitda_pct": "EBITDA / net revenue.",
    "customers": "Distinct website customers with a paid order in the period (marketplaces do not share shoppers).",
    "new_customers": "Website customers whose first paid order ever falls in the period.",
    "returning_customers": "Website customers in the period who had ordered before it.",
    "repeat_order_pct": "Website orders placed by customers who had ordered before / all website orders.",
    "orders_per_customer": "Website orders / website customers in the period.",
    "revenue_per_customer": "Website net revenue / website customers in the period.",
    "sessions": "Website sessions from web analytics (GA4).",
    "view_to_cart_pct": "Add-to-carts / product views (GA4).",
    "checkout_to_order_pct": "Paid website orders / checkouts started (GA4 + billing).",
    "conversion_pct": "Paid website orders / sessions x 100.",
    "avg_dispatch_hours": "Average hours from website order to dispatch, orders dispatched in the period.",
    "over_sla_pct": "Share of dispatched website orders slower than the dispatch promise (a business rule).",
    "cancel_rate_pct": "Cancelled website orders / website orders placed.",
    "rto_rate_pct": "Website orders returned to origin (undelivered) / website orders placed.",
    "tickets": "Customer tickets created in the period.",
    "first_reply_hours": "Average hours from ticket creation to the first reply.",
}
DEFINITIONS.update({            # positions as they stand on the latest data day
    "paid_not_dispatched": "Paid website orders that are missing in the warehouse or still PENDING there, older than the "
                           "stuck-order rule (days).",
    "paid_not_dispatched_value": "Value (ex-GST) of the paid orders not dispatched.",
    "dispatched_not_billed": "Orders the warehouse shipped that have no invoice in billing.",
    "ongoing_stockouts": "Products with zero stock in the warehouse's end-of-day count for 2+ days, still out today.",
    "overdue_pos": "Purchase orders past their promised date and not fully received.",
    "aged_stock_value": "Stock at cost whose days of cover exceed the category's markdown threshold.",
    "expiry_value_at_risk": "Stock at cost that will not sell before it expires at the current sales rate.",
    "slow_mover_stock_value": "Stock at cost on products with more days of cover than the slow-mover rule.",
    "open_tickets": "Customer tickets not closed.",
    "tickets_over_sla": "Open or answered tickets whose first reply came later than the reply promise.",
})
for _ch, _lab in {"website": "Website", "amazon": "Amazon", "nykaa": "Nykaa", "flipkart": "Flipkart",
                  "quick_commerce": "Quick commerce"}.items():
    DEFINITIONS[f"share_{_ch}"] = f"{_lab} net revenue / net revenue of all channels."
    DEFINITIONS[f"cm2_{_ch}"] = (f"{_lab}: gross margin - its commission, shipping, gateway and packaging - its own ads, "
                                 "/ its net revenue.")
OWNER = {"Sales": "chief_of_staff", "Profit (P&L)": "revenue_assurance", "Channels": "revenue_assurance",
         "Customers": "chief_of_staff", "Website": "chief_of_staff", "Operations": "revenue_assurance"}
OWNER_OVERRIDE = {"discount_pct": "margin_control", "gross_margin_pct": "margin_control", "gross_margin": "margin_control",
                  "tickets": "customer_care", "first_reply_hours": "customer_care"}


# ------------------------------------------------------------------------------------------------ periods
def periods(today: str) -> dict[str, tuple[str, str, str, str]]:
    """Each choice: (start, end, previous start, previous end)."""
    t = date.fromisoformat(today)
    iso = date.isoformat
    m0 = t.replace(day=1)
    lm_end = m0 - timedelta(days=1)
    lm0 = lm_end.replace(day=1)
    plm_end = lm0 - timedelta(days=1)

    def months_back(d: date, n: int) -> date:
        y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
        return date(y, m + 1, 1)

    q0 = months_back(m0, 3)
    mtd_prev_end = min(lm0 + timedelta(days=t.day - 1), lm_end)
    return {
        "Last 28 days": (shift(today, -27), today, shift(today, -55), shift(today, -28)),
        "Month to date": (iso(m0), today, iso(lm0), iso(mtd_prev_end)),
        "Last full month": (iso(lm0), iso(lm_end), iso(plm_end.replace(day=1)), iso(plm_end)),
        "Last 3 full months": (iso(q0), iso(lm_end), iso(months_back(q0, 3)), iso(q0 - timedelta(days=1))),
        "Last 12 months": (shift(today, -364), today, shift(today, -729), shift(today, -365)),
    }


# ------------------------------------------------------------------------------------------------ one period
class Period:
    """Lazily computed building blocks for one date range; each is computed at most once."""

    def __init__(self, conn, start: str, end: str, client=None):
        self.conn, self.start, self.end, self.client = conn, start, end, client
        self._c: dict = {}

    def _memo(self, k, f):
        if k not in self._c:
            try:
                self._c[k] = f()
            except Exception:
                self._c[k] = None
        return self._c[k]

    @property
    def has_data(self) -> bool:
        """The data covers the whole period (a comparison with a half-covered period would mislead)."""
        return self._memo("has", lambda: (self.conn.execute("select min(order_date) from fact_order_line").fetchone()[0]
                                          or "9999") <= self.start)

    @property
    def sales(self) -> dict:
        from . import sales
        return self._memo("sales", lambda: sales.summary(self.conn, self.start, self.end)) or {}

    @property
    def comp(self) -> pd.DataFrame:
        from . import pnl
        return self._memo("comp", lambda: pnl.components(self.conn, self.start, self.end, self.client))

    @property
    def pnl(self) -> dict:
        from . import pnl
        return self._memo("pnl", lambda: pnl.summary(self.conn, self.start, self.end, self.client)) or {}

    @property
    def cust(self) -> dict:
        from . import customers
        return self._memo("cust", lambda: customers.summary(self.conn, self.start, self.end)) or {}

    @property
    def web(self) -> dict:
        return self._memo("web", self._web) or {}

    def _web(self):
        if not db.table_exists(self.conn, "fact_web_daily"):
            return {}
        w = self.conn.execute("select sum(views), sum(atc), sum(checkouts) from fact_web_daily where date between ? and ?",
                              (self.start, self.end)).fetchone()
        s = self.conn.execute("select sum(sessions) from fact_web_sessions where date between ? and ?",
                              (self.start, self.end)).fetchone()[0]
        o = self.conn.execute(f"""select count(distinct order_ref) from fact_order_line where recognized = 1 and {SITE}
                                  and order_date between ? and ?""", (self.start, self.end)).fetchone()[0]
        return dict(sessions=s, views=w[0], atc=w[1], checkouts=w[2], orders=o)

    @property
    def ops(self) -> dict:
        return self._memo("ops", self._ops) or {}

    def _ops(self):
        sla = float(context(self.conn)["dispatch_sla_hours"])
        o = db.read(self.conn, f"""select order_ref, max(dispatch_hours) h, max(is_cancelled) c, max(is_rto) r
                                   from fact_order_line where {SITE} and order_date between ? and ? group by order_ref""",
                    (self.start, self.end))
        if o.empty:
            return {}
        h = o["h"].dropna()
        out = dict(cancel_rate_pct=100 * o["c"].mean(), rto_rate_pct=100 * o["r"].mean(),
                   avg_dispatch_hours=float(h.mean()) if len(h) else None,
                   over_sla_pct=100 * float((h > sla).mean()) if len(h) else None)
        if db.table_exists(self.conn, "fact_tickets"):
            t = db.read(self.conn, "select hours_to_first_response from fact_tickets where created_date between ? and ?",
                        (self.start, self.end))
            out["tickets"] = len(t)
            out["first_reply_hours"] = float(t["hours_to_first_response"].astype(float).mean()) if len(t) else None
        return out

    def channel(self, ch: str) -> dict:
        c = self.comp
        if c is None or c.empty or ch not in set(c["channel"]):
            return {}
        g = c[c["channel"] == ch].sum(numeric_only=True)
        net, tot = float(g["net"]), float(c["net"].sum())
        cm2 = net - g["cogs"] - g["commission"] - g["shipping"] - g["payment"] - g["packaging"] - g["marketing"]
        has_ads = db.table_exists(self.conn, "fact_ad_spend")
        return dict(net=net, share=100 * net / tot if tot else None,
                    cm2_pct=100 * cm2 / net if net and has_ads else None)


def _div(a, b, k=1.0):
    return k * a / b if a is not None and b else None


def _cost_to_serve(p: Period):
    c = p.comp
    if c is None or c.empty:
        return None
    return _div(float((c["commission"] + c["shipping"] + c["payment"] + c["packaging"]).sum()), float(c["net"].sum()), 100)


# ------------------------------------------------------------------------------------------------ the catalogue
def _period_metrics() -> list[Metric]:
    S, P, C, U, W, O = GROUPS[:6]
    m = [
        Metric("net_revenue", S, "Net revenue (after discounts and returns, ex-GST)", "inr", "up", lambda p: p.sales.get("net_revenue")),
        Metric("gross_sales", S, "Gross sales at MRP", "inr", "up", lambda p: p.sales.get("gross_sales")),
        Metric("orders", S, "Orders (all channels)", "count", "up", lambda p: p.sales.get("orders")),
        Metric("units", S, "Units sold", "count", "up", lambda p: p.sales.get("units")),
        Metric("aov", S, "Average order value", "inr", "up", lambda p: p.sales.get("aov")),
        Metric("discount_pct", S, "Average discount", "pct", "down", lambda p: p.sales.get("discount_pct")),
        Metric("returns", S, "Returns (refunds, ex-GST)", "inr", "down", lambda p: p.sales.get("refunds")),
        Metric("return_rate_pct", S, "Return rate (share of sales refunded)", "pct", "down",
               lambda p: _div(p.sales.get("refunds"), (p.sales.get("net_revenue") or 0) + (p.sales.get("refunds") or 0), 100)),
        Metric("gross_margin_pct", P, "Gross margin", "pct", "up", lambda p: p.sales.get("gross_margin_pct")),
        Metric("gross_margin", P, "Gross margin (rupees)", "inr", "up", lambda p: p.sales.get("gross_margin")),
        Metric("cost_to_serve_pct", P, "Cost to serve (commission, shipping, gateway, packaging)", "pct", "down", _cost_to_serve),
        Metric("cm1_pct", P, "Contribution after cost to serve (CM1)", "pct", "up", lambda p: p.pnl.get("cm1_pct")),
        Metric("marketing", P, "Marketing spend", "inr", "", lambda p: p.pnl.get("marketing") if "cm2" in p.pnl else None),
        Metric("marketing_pct", P, "Marketing, % of net revenue", "pct", "down",
               lambda p: -p.pnl["marketing_pct"] if "cm2" in p.pnl else None),
        Metric("roas", P, "Return on ad spend", "x", "up", lambda p: p.pnl.get("marketing_roas")),
        Metric("cm2_pct", P, "Contribution after marketing (CM2)", "pct", "up", lambda p: p.pnl.get("cm2_pct")),
        Metric("fixed_costs", P, "Fixed costs", "inr", "down", lambda p: p.pnl.get("fixed_costs") if "ebitda" in p.pnl else None),
        Metric("ebitda", P, "EBITDA", "inr", "up", lambda p: p.pnl.get("ebitda")),
        Metric("ebitda_pct", P, "EBITDA, % of net revenue", "pct", "up", lambda p: p.pnl.get("ebitda_pct")),
    ]
    for ch, lab in CHANNELS.items():
        m.append(Metric(f"share_{ch}", C, f"{lab}: share of net revenue", "pct", "", lambda p, ch=ch: p.channel(ch).get("share")))
        m.append(Metric(f"cm2_{ch}", C, f"{lab}: contribution after fees and ads", "pct", "up",
                        lambda p, ch=ch: p.channel(ch).get("cm2_pct")))
    m += [
        Metric("customers", U, "Website customers who ordered", "count", "up", lambda p: p.cust.get("customers")),
        Metric("new_customers", U, "New customers", "count", "up", lambda p: p.cust.get("new_customers")),
        Metric("returning_customers", U, "Returning customers", "count", "up", lambda p: p.cust.get("returning_customers")),
        Metric("repeat_order_pct", U, "Orders from returning customers", "pct", "up", lambda p: p.cust.get("repeat_order_pct")),
        Metric("orders_per_customer", U, "Orders per customer", "x", "up", lambda p: p.cust.get("orders_per_customer")),
        Metric("revenue_per_customer", U, "Revenue per customer", "inr", "up", lambda p: p.cust.get("revenue_per_customer")),
        Metric("sessions", W, "Website sessions", "count", "up", lambda p: p.web.get("sessions")),
        Metric("view_to_cart_pct", W, "Product views added to cart", "pct", "up",
               lambda p: _div(p.web.get("atc"), p.web.get("views"), 100)),
        Metric("checkout_to_order_pct", W, "Checkouts that became orders", "pct", "up",
               lambda p: _div(p.web.get("orders"), p.web.get("checkouts"), 100)),
        Metric("conversion_pct", W, "Website conversion (orders per 100 sessions)", "pct", "up",
               lambda p: _div(p.web.get("orders"), p.web.get("sessions"), 100)),
        Metric("avg_dispatch_hours", O, "Hours from order to dispatch (website)", "hours", "down", lambda p: p.ops.get("avg_dispatch_hours")),
        Metric("over_sla_pct", O, "Orders dispatched later than promised", "pct", "down", lambda p: p.ops.get("over_sla_pct")),
        Metric("cancel_rate_pct", O, "Cancelled orders (website)", "pct", "down", lambda p: p.ops.get("cancel_rate_pct")),
        Metric("rto_rate_pct", O, "Returned to origin (website)", "pct", "down", lambda p: p.ops.get("rto_rate_pct")),
        Metric("tickets", O, "Customer tickets raised", "count", "down", lambda p: p.ops.get("tickets")),
        Metric("first_reply_hours", O, "Hours to first reply on a ticket", "hours", "down", lambda p: p.ops.get("first_reply_hours")),
    ]
    return m


NOW = ["open_decisions", "high_findings", "rupees_at_stake", "paid_not_dispatched", "paid_not_dispatched_value",
       "dispatched_not_billed", "ongoing_stockouts", "stockout_lost_sales", "low_cover_skus", "overdue_pos",
       "aged_stock_value", "expiry_value_at_risk", "slow_mover_stock_value", "open_tickets", "tickets_over_sla"]


def _now_owner(name: str) -> str:
    """The specialist agent whose dashboard carries this KPI (not the Chief of staff, who sees everything)."""
    try:
        from ..platform.catalog import load_templates
        for t in load_templates().values():
            if t.id != "chief_of_staff" and name in (t.kpis or []):
                return t.id
    except Exception:
        pass
    return "chief_of_staff"


def catalogue() -> list[Metric]:
    from dataclasses import replace
    from ..platform.registry import KPIS, load_plugins
    load_plugins()
    period = [replace(m, definition=DEFINITIONS.get(m.name, ""), owner=OWNER_OVERRIDE.get(m.name, OWNER.get(m.group, "")))
              for m in _period_metrics()]
    now = [Metric(n, GROUPS[-1], KPIS.get(n).label, KPIS.get(n).unit, KPIS.get(n).better, None, "now",
                  DEFINITIONS.get(n) or KPIS.get(n).description, _now_owner(n)) for n in NOW if n in KPIS.names()]
    return period + now


def by_name() -> dict[str, Metric]:
    return {m.name: m for m in catalogue()}


# ------------------------------------------------------------------------------------------------ choices
def _key(user: str) -> str:
    return f"scorecard:{user}" if user else "scorecard"


def get_choice(conn, user: str = "") -> dict:
    """{'rows': [kpi names shown in the table], 'tiles': [up to six shown on top]}; default = everything + six tiles."""
    from ..platform.home import _ensure_prefs
    _ensure_prefs(conn)
    r = (conn.execute("select value from ui_prefs where key = ?", (_key(user),)).fetchone()
         or conn.execute("select value from ui_prefs where key = 'scorecard'").fetchone())
    known = by_name()
    c = json.loads(r[0]) if r else {}
    rows = [n for n in c.get("rows", list(known)) if n in known]
    tiles = [n for n in c.get("tiles", DEFAULT_TILES) if n in known][:MAX_TILES]
    return dict(rows=rows, tiles=tiles)


def set_choice(conn, rows: list[str] | None, tiles: list[str] | None = None, user: str = "") -> dict:
    """Save one person's KPIs (None = back to the default: every KPI, the default six tiles)."""
    from ..platform.home import _ensure_prefs
    _ensure_prefs(conn)
    if rows is None:
        conn.execute("delete from ui_prefs where key = ?", (_key(user),))
    else:
        known = by_name()
        rows = list(dict.fromkeys(n for n in rows if n in known))
        tiles = list(dict.fromkeys(n for n in (tiles or []) if n in known))
        if len(tiles) > MAX_TILES:
            raise ValueError(f"At most {MAX_TILES} tiles: {len(tiles)} ticked.")
        conn.execute("insert or replace into ui_prefs values (?, ?)", (_key(user), json.dumps(dict(rows=rows, tiles=tiles))))
    conn.commit()
    return get_choice(conn, user)


# ------------------------------------------------------------------------------------------------ the values
def _now_values(conn, names: list[str]) -> dict:
    from ..platform.dashboards import kpi_values
    return {k["name"]: k["value"] for k in kpi_values(conn, names)}


def change(m: Metric, now, before) -> tuple[float | None, str, str]:
    """(change, text, tone). Percentages and ratios change in points / x; amounts and counts in %."""
    if now is None or before is None:
        return None, "", ""
    if m.unit in ("pct", "x"):
        d = float(now) - float(before)
        txt = f"{d:+.1f} pts" if m.unit == "pct" else f"{d:+.1f}x"
    else:
        if not before:
            return None, "", ""
        d = 100 * (float(now) - float(before)) / abs(float(before))
        txt = f"{d:+.1f}%"
    tone = "" if not m.better or abs(d) < 0.05 else ("good" if (d > 0) == (m.better == "up") else "bad")
    return d, txt, tone


def compute(conn, today: str, period: str, names: list[str] | None = None, client=None) -> pd.DataFrame:
    """One row per KPI: group, label, unit, value now and in the previous period, the change and whether it is good.
    KPIs with no data in either period are left out (e.g. no ad spend data: no marketing rows)."""
    from ..platform.dashboards import fmt_value
    start, end, ps, pe = periods(today)[period]
    cur, prev = Period(conn, start, end, client), Period(conn, ps, pe, client)
    cat = catalogue()
    want = [m for m in cat if names is None or m.name in set(names)]
    nows = _now_values(conn, [m.name for m in want if m.kind == "now"])
    rows = []
    for m in want:
        if m.kind == "now":
            v, b = nows.get(m.name), None
        else:
            v = m.fn(cur)
            b = m.fn(prev) if prev.has_data else None
        if v is None and b is None:
            continue
        d, txt, tone = change(m, v, b)
        rows.append(dict(name=m.name, group=m.group, kpi=m.label, unit=m.unit, kind=m.kind,
                         value=None if v is None else float(v), previous=None if b is None else float(b),
                         this_period=fmt_value(v, m.unit) if v is not None else "–",
                         previous_period=("now" if m.kind == "now" else fmt_value(b, m.unit) if b is not None else "–"),
                         change=txt, change_value=d, tone=tone))
    df = pd.DataFrame(rows)
    if len(df):
        df["group"] = pd.Categorical(df["group"], GROUPS, ordered=True)
        order = {m.name: i for i, m in enumerate(cat)}
        df = df.assign(_o=df["name"].map(order)).sort_values(["group", "_o"]).drop(columns="_o").reset_index(drop=True)
        df["group"] = df["group"].astype(str)
    df.attrs.update(start=start, end=end, prev_start=ps, prev_end=pe, period=period)
    return df
