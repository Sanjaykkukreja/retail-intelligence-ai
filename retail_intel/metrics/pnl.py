"""Profit and loss from sales down to EBITDA, by month and by channel.

    Gross sales (at MRP)                     qty x MRP of recognized lines
  - Discounts
  = Net sales before returns
  - Returns                                  refunds ex-GST
  = Net revenue
  - COGS                                     landed cost of the units sold
  = Gross margin
  - Channel commission and fees              marketplace commission % of sales + fixed fee per order
  - Shipping and fulfilment                  website: per shipped order (RTOs pay both ways); channels: per unit
  - Payment gateway and COD                  website: % of prepaid value, a fee per COD order
  - Packaging                                per shipped order
  = Contribution margin 1 (CM1)              what each sale leaves after the cost of getting it to the customer
  - Marketing                                ad spend by platform; influencer spend split by sales
  = Contribution margin 2 (CM2)
  - Fixed costs                              salaries, rent and warehouse, tech, agency, admin
  = EBITDA

The rates (commission, shipping, gateway, packaging) come from the client setup [pnl] block; the defaults below are
typical Indian rates for a beauty brand and are an ASSUMPTION until the client's contracts are entered. Ad spend and
fixed costs come from the data (marketing/ad_spend_daily, finance/opex_monthly). Without them the statement stops at CM1.
"""
from __future__ import annotations

import pandas as pd

from .. import db

DEFAULT_RATES = {
    "website": dict(commission_pct=0.0, fee_per_order=0.0, shipping_per_order=65.0, shipping_per_unit=0.0,
                    rto_shipping_multiple=2.0, pg_pct=2.0, cod_fee=40.0, packaging_per_order=18.0),
    "amazon": dict(commission_pct=14.0, fee_per_order=25.0, shipping_per_order=55.0, packaging_per_order=12.0),
    "nykaa": dict(commission_pct=30.0, fee_per_order=0.0, shipping_per_unit=10.0, packaging_per_order=4.0),
    "flipkart": dict(commission_pct=13.0, fee_per_order=20.0, shipping_per_order=60.0, packaging_per_order=12.0),
    "quick_commerce": dict(commission_pct=28.0, fee_per_order=0.0, shipping_per_unit=8.0, packaging_per_order=3.0),
}
LABEL = {"website": "Website", "amazon": "Amazon", "nykaa": "Nykaa", "flipkart": "Flipkart",
         "quick_commerce": "Quick commerce"}
LINES = ["Gross sales (MRP)", "Discounts", "Net sales before returns", "Returns", "Net revenue", "COGS",
         "Gross margin", "Channel commission and fees", "Shipping and fulfilment", "Payment gateway and COD",
         "Packaging", "Contribution margin 1", "Marketing", "Contribution margin 2", "Fixed costs", "EBITDA"]
TOTALS = {"Net sales before returns", "Net revenue", "Gross margin", "Contribution margin 1", "Contribution margin 2",
          "EBITDA"}


def rates(client=None) -> dict:
    """The default rate card with the client's [pnl] overrides on top."""
    over = (getattr(client, "pnl", None) or {}).get("channels", {}) if client is not None else {}
    out = {}
    for ch in set(DEFAULT_RATES) | set(over):
        base = {k: 0.0 for k in DEFAULT_RATES["website"]}
        out[ch] = {**base, **DEFAULT_RATES.get(ch, {}), **over.get(ch, {})}
    return out


def has_costs(conn) -> dict:
    return dict(marketing=db.table_exists(conn, "fact_ad_spend"), fixed=db.table_exists(conn, "fact_opex"))


def _lines(conn, start: str, end: str) -> pd.DataFrame:
    return db.read(conn, """
        select substr(order_date, 1, 7) as month, coalesce(channel, 'website') as channel, order_ref, payment_mode,
               qty, gross_value, discount_amt, taxable_value, refund_ex_tax, net_revenue, cogs, recognized,
               is_cancelled, is_rto, coalesce(channel_orders, 0) as channel_orders
        from fact_order_line where order_date between ? and ?""", (start, end))


def components(conn, start: str, end: str, client=None) -> pd.DataFrame:
    """One row per month x channel with every P&L line (rupees, ex-GST). Remembered until the data changes."""
    import json
    from .common import data_memo
    R = rates(client)
    return data_memo(conn, ("pnl_components", start, end, json.dumps(R, sort_keys=True)),
                     lambda: _components(conn, start, end, R))


def _components(conn, start: str, end: str, R: dict) -> pd.DataFrame:
    ol = _lines(conn, start, end)
    if ol.empty:
        return pd.DataFrame()
    rec = ol[ol["recognized"] == 1]
    g = rec.groupby(["month", "channel"]).agg(
        gross=("gross_value", "sum"), disc=("discount_amt", "sum"), net_before=("taxable_value", "sum"),
        returns=("refund_ex_tax", "sum"), net=("net_revenue", "sum"), cogs=("cogs", "sum"), units=("qty", "sum"),
        ch_orders=("channel_orders", "sum")).reset_index()
    # website orders: shipped (recognized or returned to origin), how they were paid
    site = ol[(ol["channel"] == "website") & (ol["is_cancelled"] == 0)]
    o = site.groupby(["month", "order_ref"]).agg(rto=("is_rto", "max"), pm=("payment_mode", "first"),
                                                 value=("taxable_value", "sum")).reset_index()
    o["prepaid_value"] = o["value"].where(o["pm"] != "COD", 0.0) * 1.18
    wo = o.groupby("month").agg(shipped=("order_ref", "count"), rto=("rto", "sum"),
                                cod=("pm", lambda s: int((s == "COD").sum())), prepaid_value=("prepaid_value", "sum"))
    rows = []
    for r in g.itertuples():
        rt = R.get(r.channel, R["website"])
        if r.channel == "website":
            w = wo.loc[r.month] if r.month in wo.index else None
            shipped = float(w["shipped"]) if w is not None else 0.0
            rto = float(w["rto"]) if w is not None else 0.0
            orders = shipped - rto
            ship = rt["shipping_per_order"] * (orders + rto * rt["rto_shipping_multiple"])
            pg = rt["pg_pct"] / 100 * (float(w["prepaid_value"]) if w is not None else 0.0) + rt["cod_fee"] * (
                float(w["cod"]) if w is not None else 0.0)
            pack = rt["packaging_per_order"] * shipped
            comm = 0.0
        else:
            orders = float(r.ch_orders)
            ship = rt["shipping_per_unit"] * r.units + rt["shipping_per_order"] * orders
            pg = 0.0
            pack = rt["packaging_per_order"] * orders
            comm = rt["commission_pct"] / 100 * r.net_before + rt["fee_per_order"] * orders
        rows.append(dict(month=r.month, channel=r.channel, orders=orders, units=r.units, gross=r.gross, disc=r.disc,
                         net_before=r.net_before, returns=r.returns, net=r.net, cogs=r.cogs, commission=comm,
                         shipping=ship, payment=pg, packaging=pack))
    df = pd.DataFrame(rows)
    df["marketing"] = 0.0
    if has_costs(conn)["marketing"]:
        ads = db.read(conn, "select substr(date, 1, 7) as month, channel, sum(spend) as spend from fact_ad_spend "
                            "where date between ? and ? group by 1, 2", (start, end))
        for a in ads.itertuples():
            if a.channel == "all":                       # influencers: split by each channel's share of the month
                m = df["month"] == a.month
                tot = df.loc[m, "net"].sum()
                if tot:
                    df.loc[m, "marketing"] += a.spend * df.loc[m, "net"] / tot
            else:
                m = (df["month"] == a.month) & (df["channel"] == a.channel)
                if m.any():
                    df.loc[m, "marketing"] += a.spend
    return df


def _period_opex(conn, start: str, end: str) -> pd.Series:
    """Fixed costs per month, pro-rated for a part month at either end."""
    if not has_costs(conn)["fixed"]:
        return pd.Series(dtype=float)
    o = db.read(conn, "select month, sum(amount) as amount from fact_opex group by month").set_index("month")["amount"]
    days = pd.date_range(start, end)
    share = days.to_period("M").value_counts() / pd.Series({p: p.days_in_month for p in days.to_period("M").unique()})
    share.index = share.index.astype(str)
    return (o.reindex(share.index).fillna(0) * share).dropna()


def _statement(c: pd.DataFrame, fixed: float, with_marketing: bool, with_fixed: bool) -> dict:
    s = {k: float(c[k].sum()) for k in ["gross", "disc", "net_before", "returns", "net", "cogs", "commission",
                                         "shipping", "payment", "packaging", "marketing", "orders"]}
    gm = s["net"] - s["cogs"]
    cm1 = gm - s["commission"] - s["shipping"] - s["payment"] - s["packaging"]
    cm2 = cm1 - s["marketing"]
    vals = {"Gross sales (MRP)": s["gross"], "Discounts": -s["disc"], "Net sales before returns": s["net_before"],
            "Returns": -s["returns"], "Net revenue": s["net"], "COGS": -s["cogs"], "Gross margin": gm,
            "Channel commission and fees": -s["commission"], "Shipping and fulfilment": -s["shipping"],
            "Payment gateway and COD": -s["payment"], "Packaging": -s["packaging"], "Contribution margin 1": cm1}
    if with_marketing:
        vals |= {"Marketing": -s["marketing"], "Contribution margin 2": cm2}
    if with_fixed and with_marketing:
        vals |= {"Fixed costs": -fixed, "EBITDA": cm2 - fixed}
    return vals


def statement(conn, start: str, end: str, by: str = "month", client=None) -> pd.DataFrame:
    """The P&L as a table: one row per line, one column per month (by='month') or channel (by='channel'), plus the
    total and each line as % of net revenue. Costs are negative."""
    c = components(conn, start, end, client)
    if c.empty:
        return pd.DataFrame()
    hc = has_costs(conn)
    opex = _period_opex(conn, start, end)
    cols = {}
    if by == "channel":
        for ch in [k for k in LABEL if k in set(c["channel"])]:
            cols[LABEL[ch]] = _statement(c[c["channel"] == ch], 0.0, hc["marketing"], False)
    else:
        for m in sorted(c["month"].unique()):
            cols[m] = _statement(c[c["month"] == m], float(opex.get(m, 0.0)), hc["marketing"], hc["fixed"])
    cols["Total"] = _statement(c, float(opex.sum()), hc["marketing"], hc["fixed"])
    out = pd.DataFrame(cols).reindex([l for l in LINES if l in cols["Total"]])
    out["% of net revenue"] = (100 * out["Total"] / out.loc["Net revenue", "Total"]).round(1)
    out.index.name = "line"
    return out


def summary(conn, start: str, end: str, client=None) -> dict:
    """Headline numbers for a period: net revenue, gross margin, CM1, CM2, EBITDA (rupees and % of net revenue)."""
    s = statement(conn, start, end, "month", client)
    if s.empty:
        return {}
    t = s["Total"]
    out = {"start": start, "end": end}
    for k, name in [("net_revenue", "Net revenue"), ("gross_margin", "Gross margin"), ("cm1", "Contribution margin 1"),
                    ("cm2", "Contribution margin 2"), ("marketing", "Marketing"), ("fixed_costs", "Fixed costs"),
                    ("ebitda", "EBITDA")]:
        if name in t:
            out[k] = round(float(abs(t[name]) if k in ("marketing", "fixed_costs") else t[name]), 2)
            out[k + "_pct"] = round(100 * float(t[name]) / float(t["Net revenue"]), 1) if k not in (
                "net_revenue",) else 100.0
    c = components(conn, start, end, client)
    out["marketing_roas"] = round(float(c["net"].sum() / c["marketing"].sum()), 2) if c["marketing"].sum() else None
    out["rates_note"] = "Channel rates are typical assumptions until the client's contracts are entered."
    return out


def channel_economics(conn, start: str, end: str, client=None) -> pd.DataFrame:
    """Per channel: sales, share, orders, average order value, gross margin %, CM1 %, marketing, ROAS and CM2 %."""
    c = components(conn, start, end, client)
    if c.empty:
        return pd.DataFrame()
    g = c.groupby("channel").sum(numeric_only=True)
    gm = g["net"] - g["cogs"]
    cm1 = gm - g["commission"] - g["shipping"] - g["payment"] - g["packaging"]
    out = pd.DataFrame({
        "channel": [LABEL.get(i, i) for i in g.index],
        "net_revenue": g["net"].round(0),
        "share_pct": (100 * g["net"] / g["net"].sum()).round(1),
        "orders": g["orders"].round(0),
        "aov": (g["net"] / g["orders"].where(g["orders"] > 0)).round(0),
        "gross_margin_pct": (100 * gm / g["net"]).round(1),
        "cost_to_serve_pct": (100 * (g["commission"] + g["shipping"] + g["payment"] + g["packaging"]) / g["net"]).round(1),
        "cm1_pct": (100 * cm1 / g["net"]).round(1),
        "marketing": g["marketing"].round(0),
        "roas": (g["net"] / g["marketing"].where(g["marketing"] > 0)).round(2),
        "cm2_pct": (100 * (cm1 - g["marketing"]) / g["net"]).round(1),
    }).sort_values("net_revenue", ascending=False).reset_index(drop=True)
    return out


def monthly_trend(conn, start: str, end: str, client=None) -> pd.DataFrame:
    """Per month: net revenue and gross margin %, CM1 %, CM2 % and EBITDA %."""
    s = statement(conn, start, end, "month", client)
    if s.empty:
        return pd.DataFrame()
    s = s.drop(columns=["Total", "% of net revenue"])
    rows = []
    for m in s.columns:
        col, net = s[m], s[m]["Net revenue"]
        r = dict(month=m, net_revenue=round(float(net), 0))
        for k, name in [("gross_margin_pct", "Gross margin"), ("cm1_pct", "Contribution margin 1"),
                        ("cm2_pct", "Contribution margin 2"), ("ebitda_pct", "EBITDA")]:
            if name in col.index:
                r[k] = round(100 * float(col[name]) / float(net), 1) if net else None
        rows.append(r)
    return pd.DataFrame(rows)
