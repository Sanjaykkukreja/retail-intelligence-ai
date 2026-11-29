"""Margin control: approved vs unapproved discounts, the month's margin against target, and aged-stock markdowns.

discount_compliance   every line at or above the deep-discount rule is checked against the approved offers active that
                      day (sitewide, its category, or its SKU): approved / deeper than approved / not approved.
                      Only the last two are leakage to call out; approved markdowns are a planned cost.
month_margin          month-to-date sales and gross margin vs the target, a month-end projection (MTD plus the last
                      7 days' daily average for the days left), the gap in rupees, and what stopping unapproved
                      discounts would recover.
aged_stock_markdowns  SKUs whose days of cover exceed the category's markdown threshold, with a discount tier capped so
                      gross margin stays above the floor, expected units cleared (ASSUMED elasticity) and cash released.
"""
from __future__ import annotations

import calendar
from datetime import date

import pandas as pd

from .. import db
from . import inventory
from .common import as_of as _as_of, context, shift

STATUS_ORDER = {"not approved": 0, "deeper than approved": 1, "approved": 2}


def approved_offers(conn) -> pd.DataFrame:
    if not db.table_exists(conn, "fact_offers"):
        return pd.DataFrame(columns=["offer_id", "name", "scope", "scope_value", "max_discount_pct", "start", "end",
                                     "reason", "source"])
    return db.read(conn, "select * from fact_offers")


def discount_compliance(conn, start: str, end: str) -> dict:
    """Deep-discount lines in the period, each classified against the approved offers active on its date."""
    ctx = context(conn)
    deep, target = float(ctx["deep_discount_pct"]), float(ctx["gross_margin_target_pct"])
    lines = db.read(conn, """select f.order_date, f.master_sku_id, p.name, p.category, f.qty, f.discount_pct,
                                    f.taxable_value, f.cogs from fact_order_line f join dim_product p using (master_sku_id)
                             where f.recognized = 1 and f.discount_pct >= ? and f.order_date between ? and ?
                               and coalesce(f.channel, 'website') = 'website'""",       # the offers register is for our website
                    (deep - 0.01, start, end))
    if lines.empty:
        return dict(deep_discount_rule_pct=deep, skus=pd.DataFrame(), totals={})
    offers = approved_offers(conn)
    best = pd.Series(0.0, index=lines.index)
    ids = pd.Series("", index=lines.index)
    for _, o in offers.iterrows():
        on = (lines["order_date"] >= str(o["start"])) & (lines["order_date"] <= str(o["end"]))
        if o["scope"] == "category":
            on &= lines["category"] == o["scope_value"]
        elif o["scope"] == "sku":
            on &= lines["master_sku_id"].astype(str) == str(o["scope_value"])
        better = on & (float(o["max_discount_pct"]) > best)
        best[better] = float(o["max_discount_pct"])
        ids[better] = o["offer_id"]
    lines["approved_up_to_pct"] = best
    lines["offer_id"] = ids
    lines["status"] = "not approved"
    lines.loc[best > 0, "status"] = "deeper than approved"
    lines.loc[(best > 0) & (lines["discount_pct"] <= best + 0.5), "status"] = "approved"
    lines["shortfall"] = (target / 100 * lines["taxable_value"] - (lines["taxable_value"] - lines["cogs"])).clip(lower=0)
    g = lines.groupby(["master_sku_id", "name", "category"]).agg(
        lines=("qty", "size"), units=("qty", "sum"), avg_discount_pct=("discount_pct", "mean"),
        approved_up_to_pct=("approved_up_to_pct", "min"), net_revenue=("taxable_value", "sum"),
        gross_margin=("taxable_value", lambda s: float((s - lines.loc[s.index, "cogs"]).sum())),
        shortfall_vs_target_inr=("shortfall", "sum"), status=("status", lambda s: min(s, key=STATUS_ORDER.get)),
        offers=("offer_id", lambda s: ", ".join(sorted(set(x for x in s if x)))),
        first_date=("order_date", "min"), last_date=("order_date", "max")).reset_index()
    g["gross_margin_pct"] = 100 * g["gross_margin"] / g["net_revenue"]
    g = g.sort_values(["status", "shortfall_vs_target_inr"], key=lambda c: c.map(STATUS_ORDER) if c.name == "status" else -c)
    by = lines.groupby("status")["shortfall"].sum()
    totals = dict(unapproved_shortfall_inr=round(float(by.get("not approved", 0) + by.get("deeper than approved", 0)), 2),
                  approved_markdown_cost_inr=round(float(by.get("approved", 0)), 2),
                  lines_not_approved=int((lines["status"] == "not approved").sum()),
                  lines_deeper_than_approved=int((lines["status"] == "deeper than approved").sum()),
                  lines_approved=int((lines["status"] == "approved").sum()))
    return dict(deep_discount_rule_pct=deep, margin_target_pct=target, totals=totals, skus=g.round(2).reset_index(drop=True))


def unapproved_discounts(conn, days: int = 28) -> pd.DataFrame:
    a = _as_of(conn)
    s = discount_compliance(conn, shift(a, -(days - 1)), a)["skus"]
    return s[s["status"] != "approved"].reset_index(drop=True) if len(s) else s


def month_margin(conn, as_of: str | None = None) -> dict:
    as_of = as_of or _as_of(conn)
    d = date.fromisoformat(as_of)
    m0 = d.replace(day=1).isoformat()
    days_in = calendar.monthrange(d.year, d.month)[1]
    left = days_in - d.day
    target = float(context(conn)["monthly_margin_target_pct"])

    def agg(a, b):
        r = conn.execute("""select coalesce(sum(taxable_value), 0), coalesce(sum(taxable_value - cogs), 0)
                            from fact_order_line where recognized = 1 and order_date between ? and ?""", (a, b)).fetchone()
        return float(r[0]), float(r[1])
    mtd_s, mtd_m = agg(m0, as_of)
    l7_s, l7_m = agg(shift(as_of, -6), as_of)
    proj_s, proj_m = mtd_s + l7_s / 7 * left, mtd_m + l7_m / 7 * left
    comp = discount_compliance(conn, m0, as_of)["totals"]
    unapproved_mtd = comp.get("unapproved_shortfall_inr", 0.0)
    gap = target / 100 * proj_s - proj_m
    return dict(month=as_of[:7], as_of=as_of, days_left=left, margin_target_pct=target,
                mtd_sales_ex_gst=round(mtd_s, 0), mtd_gross_margin=round(mtd_m, 0),
                mtd_margin_pct=round(100 * mtd_m / mtd_s, 2) if mtd_s else None,
                projected_month_sales=round(proj_s, 0), projected_month_margin_pct=round(100 * proj_m / proj_s, 2) if proj_s else None,
                projected_gap_to_target_inr=round(gap, 0), on_track=gap <= 0,
                unapproved_discount_shortfall_mtd_inr=round(unapproved_mtd, 0),
                levers=[f"Stop discounts deeper than approved: they cost Rs {unapproved_mtd:,.0f} of margin this month so far"
                        + (" - enough to close the gap." if unapproved_mtd >= gap else "."),
                        "Hold sitewide discounts on SKUs below the margin target; keep markdowns to aged or near-expiry stock.",
                        "Push full-price, higher-margin categories in the days left (see the category scorecard)."]
                if gap > 0 else ["On track: keep discounts within approved offers."],
                note="Projection = month-to-date + last 7 days' daily average for the days left in the month.")


def aged_stock_markdowns(conn, policy_for, as_of: str | None = None) -> pd.DataFrame:
    """Aged stock by the category's threshold; discount tier capped so margin stays above the floor."""
    as_of = as_of or _as_of(conn)
    elastic = float(context(conn)["markdown_elasticity"])
    pos = inventory.position(conn, as_of)
    offers = approved_offers(conn)
    live = offers[(offers["end"] >= as_of) & (offers["start"] <= shift(as_of, 30))]
    rows = []
    for _, r in pos.iterrows():
        pol = policy_for(r["category"])
        thr = int(pol.get("markdown_after_days", 90))
        demand, on_hand = float(r["run_rate"] or 0), float(r["on_hand"] or 0)
        if on_hand <= 0:
            continue
        cover = on_hand / demand if demand > 0 else None
        if cover is not None and cover <= thr:
            continue
        excess = on_hand - demand * thr if cover is not None else on_hand
        tier = 30 if cover is None else 10 if cover <= 1.5 * thr else 20 if cover <= 2.5 * thr else 30
        price = float(r["mrp"] or 0) / 1.18                       # ex-GST list price
        cost = float(r["avg_unit_cost"] or 0)
        floor = float(pol.get("markdown_floor_margin_pct", 20))
        max_disc = max(0.0, 100 * (1 - cost / (price * (1 - floor / 100)))) if price > 0 else 0.0
        disc = min(tier, int(max_disc // 5 * 5))
        lift = 1 + elastic * disc / 100
        cleared_30d = min(on_hand, demand * lift * 30)
        already = live[(live["scope"] == "sku") & (live["scope_value"].astype(str) == str(r["master_sku_id"]))]
        rows.append(dict(master_sku_id=r["master_sku_id"], name=r["name"], category=r["category"], on_hand=on_hand,
                         daily_demand=round(demand, 2), days_of_cover=None if cover is None else round(cover),
                         threshold_days=thr, excess_units=round(excess), suggested_discount_pct=disc,
                         max_discount_for_floor_pct=round(max_disc, 1),
                         margin_after_discount_pct=round(100 * (1 - cost / (price * (1 - disc / 100))), 1) if price and disc < 100 else None,
                         units_cleared_30d=round(cleared_30d), cash_released_at_cost=round(cleared_30d * cost),
                         stock_value_at_cost=round(on_hand * cost), already_approved_offer=", ".join(already["offer_id"]),
                         why=(f"no sales in the last 28 days: consider liquidation or a vendor return" if cover is None
                              else f"{cover:.0f} days of cover vs {thr}-day threshold for {r['category']}")
                         + ("" if disc == tier else f"; discount capped at {disc}% to keep margin above {floor:.0f}%")))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.sort_values("stock_value_at_cost", ascending=False).reset_index(drop=True)
