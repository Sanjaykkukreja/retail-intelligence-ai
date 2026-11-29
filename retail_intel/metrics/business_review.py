"""Business review for the owner: are we growing against last year, month on month when that is a fair comparison,
which categories grow and which do not, and how healthy each is (margin, stock cover, aged stock, stockouts).

Fair comparisons:
  year on year     same dates last year, 364 days earlier (same weekdays). Older years come from a daily summary by
                   category (fact_category_history), which is how clients usually supply history.
  like for like    average sales per NORMAL day, leaving out festive and sale days (retail calendar) in both periods.
                   Diwali moves between October and November; calendar growth alone would mislead.
  month on month   shown only when both months have the same status (festive, sale or normal); otherwise the reason
                   is given and year on year is the comparison to use.
Sales here = sales ex-GST after discount, before refunds (the definition the history uses).
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

import pandas as pd

from .. import db
from . import inventory
from .common import as_of as _as_of, context

LY_DAYS = 364
GROWING, DECLINING = 5.0, -5.0      # percent, like for like


def daily_sales(conn) -> pd.DataFrame:
    """date, category, sales, gross_margin, units: order data where we have it, the history summary before that."""
    cy = db.read(conn, """select f.order_date as date, p.category, sum(f.taxable_value) as sales,
                                 sum(f.taxable_value - f.cogs) as gross_margin, sum(f.qty) as units
                          from fact_order_line f join dim_product p using (master_sku_id)
                          where f.recognized = 1 group by 1, 2""")
    first = cy["date"].min()
    if db.table_exists(conn, "fact_category_history"):
        h = db.read(conn, """select date, category, sales_ex_gst as sales, gross_margin, units from fact_category_history
                             where date < ?""", (first,))
        cy = pd.concat([h, cy], ignore_index=True)
    return cy


def event_map(events) -> dict[str, tuple[str, str]]:
    """date -> (event name, kind) for every day of every calendar event."""
    out = {}
    for name, s, e, kind in events:
        d, end = date.fromisoformat(s), date.fromisoformat(e)
        while d <= end:
            out[d.isoformat()] = (name, kind)
            d += timedelta(days=1)
    return out


def _period(df, start, end, cat=None):
    x = df[(df["date"] >= start) & (df["date"] <= end)]
    return x if cat is None else x[x["category"] == cat]


def compare(df, ev: dict, start: str, end: str, cat: str | None = None) -> dict:
    """This period vs the same dates last year: calendar growth and like-for-like (normal days only) growth."""
    ly_s = (date.fromisoformat(start) - timedelta(days=LY_DAYS)).isoformat()
    ly_e = (date.fromisoformat(end) - timedelta(days=LY_DAYS)).isoformat()
    cur, prev = _period(df, start, end, cat), _period(df, ly_s, ly_e, cat)
    if prev.empty:
        return dict(sales=round(float(cur["sales"].sum())), yoy_pct=None, like_for_like_pct=None, note="no history for last year")
    cs, ps = float(cur["sales"].sum()), float(prev["sales"].sum())
    def normal_avg(x, s, e):            # per CALENDAR normal day: days with no sales count as zero
        days = [d.isoformat() for d in pd.date_range(s, e).date if d.isoformat() not in ev]
        return (float(x[x["date"].isin(days)]["sales"].sum()) / len(days)) if days else None
    cn, pn = normal_avg(cur, start, end), normal_avg(prev, ly_s, ly_e)
    lfl = 100 * (cn / pn - 1) if cn is not None and pn else None
    cur_ev = sorted({ev[d][0] for d in cur["date"].unique() if d in ev})
    prev_ev = sorted({ev[d][0] for d in prev["date"].unique() if d in ev})
    note = ""
    if cur_ev != prev_ev and (cur_ev or prev_ev):
        note = (f"Not like for like: this period has {', '.join(cur_ev) or 'no events'}; last year's same dates had "
                f"{', '.join(prev_ev) or 'no events'}. Use the like-for-like growth.")
    return dict(sales=round(cs), sales_last_year=round(ps), yoy_pct=round(100 * (cs / ps - 1), 1) if ps else None,
                like_for_like_pct=None if lfl is None else round(lfl, 1),
                margin_pct=round(100 * float(cur["gross_margin"].sum()) / cs, 1) if cs else None,
                margin_last_year_pct=round(100 * float(prev["gross_margin"].sum()) / ps, 1) if ps else None,
                events_now=cur_ev, events_last_year=prev_ev, note=note)


def monthly(conn, client, months: int = 13) -> pd.DataFrame:
    """Month by month: sales, margin, status (festive / sale / normal), YoY, and MoM only when comparable."""
    df = daily_sales(conn)
    ev = event_map(client.events())
    as_of = _as_of(conn)
    df = df[df["date"] <= as_of]
    df["month"] = df["date"].str[:7]
    m = df.groupby("month").agg(sales=("sales", "sum"), gross_margin=("gross_margin", "sum"),
                                days=("date", "nunique")).reset_index()

    def status(month):
        days = [d for d in ev if d.startswith(month)]
        kinds = {ev[d][1] for d in days}
        return ("festive" if "festive" in kinds else "sale" if "sale" in kinds else "normal"), \
            ", ".join(sorted({ev[d][0] for d in days}))
    m[["status", "events"]] = m["month"].apply(lambda x: pd.Series(status(x)))
    m["margin_pct"] = (100 * m["gross_margin"] / m["sales"]).round(1)
    m["partial_month"] = m["month"] == as_of[:7]
    by = m.set_index("month")
    rows = []
    for _, r in m.iterrows():
        y, mo = int(r["month"][:4]), int(r["month"][5:])
        ly = f"{y - 1}-{mo:02d}"
        pm = f"{y - (mo == 1)}-{(mo - 2) % 12 + 1:02d}"
        yoy = mom = None
        reason = yoy_note = ""
        full = calendar.monthrange(y, mo)[1]
        if r["partial_month"]:
            yoy_note = "month not finished: see month to date vs same days last year"
        elif ly in by.index and by.loc[ly, "days"] >= full - 1:
            yoy = round(100 * (r["sales"] / by.loc[ly, "sales"] - 1), 1)
            if by.loc[ly, "status"] != r["status"]:
                yoy_note = (f"calendar shift: last year this was a {by.loc[ly, 'status']} month "
                            f"({by.loc[ly, 'events']}), now {r['status']}")
        elif ly in by.index:
            yoy_note = "last year's month is incomplete in the history"
        if pm in by.index:
            if by.loc[pm, "status"] == r["status"] and not r["partial_month"]:
                mom = round(100 * (r["sales"] / r["days"] / (by.loc[pm, "sales"] / by.loc[pm, "days"]) - 1), 1)
            elif by.loc[pm, "status"] != r["status"]:
                reason = f"not comparable: {by.loc[pm, 'status']} month vs {r['status']} month"
            else:
                reason = "month not finished"
        rows.append(dict(month=r["month"], sales=round(r["sales"]), margin_pct=r["margin_pct"], status=r["status"],
                         events=r["events"], yoy_pct=yoy, yoy_note=yoy_note, mom_per_day_pct=mom, mom_note=reason,
                         partial=bool(r["partial_month"])))
    return pd.DataFrame(rows).tail(months).reset_index(drop=True)


def category_scorecard(conn, client, days: int = 28) -> pd.DataFrame:
    """Per category: growth (calendar and like for like), margin vs target, stock cover, aged stock, stockouts, verdict."""
    from .margin import aged_stock_markdowns
    as_of = _as_of(conn)
    start = (date.fromisoformat(as_of) - timedelta(days=days - 1)).isoformat()
    df = daily_sales(conn)
    ev = event_map(client.events())
    target = float(context(conn)["monthly_margin_target_pct"])
    pos = inventory.position(conn, as_of)
    cover = pos.groupby("category").agg(on_hand=("on_hand", "sum"), run_rate=("run_rate", "sum"),
                                        stock_value=("stock_value_at_cost", "sum"))
    aged = aged_stock_markdowns(conn, client.policy_for, as_of)
    aged_v = aged.groupby("category")["stock_value_at_cost"].sum() if len(aged) else pd.Series(dtype=float)
    so = inventory.stockout_events(conn, as_of, min_days=2, min_lost_units=5)
    so = so[so["ongoing"].astype(bool)] if len(so) else so
    names = db.read(conn, "select master_sku_id, category from dim_product")
    lost = so.merge(names, on="master_sku_id").groupby("category")["est_lost_revenue"].sum() if len(so) else pd.Series(dtype=float)
    rows = []
    for cat in sorted(df["category"].dropna().unique()):
        c = compare(df, ev, start, as_of, cat)
        lfl = c.get("like_for_like_pct")
        verdict = ("no history" if lfl is None else "growing" if lfl >= GROWING else
                   "declining" if lfl <= DECLINING else "flat")
        doc = float(cover.loc[cat, "on_hand"] / cover.loc[cat, "run_rate"]) if cat in cover.index and cover.loc[cat, "run_rate"] else None
        pol = client.policy_for(cat)
        flags = []
        if verdict == "declining":
            flags.append(f"sales down {abs(lfl):.0f}% like for like")
        if c.get("margin_pct") is not None and c["margin_pct"] < target:
            flags.append(f"margin {c['margin_pct']:.1f}% below the {target:.0f}% target")
        if c.get("margin_pct") is not None and c.get("margin_last_year_pct") is not None \
                and c["margin_pct"] < c["margin_last_year_pct"] - 1:
            flags.append(f"margin down {c['margin_last_year_pct'] - c['margin_pct']:.1f} pts vs last year")
        if doc is not None and doc > pol.get("markdown_after_days", 90):
            flags.append(f"overstocked: {doc:.0f} days of cover")
        if doc is not None and doc < pol.get("lead_time_days", 21):
            flags.append(f"cover {doc:.0f} days is below the {pol.get('lead_time_days')}-day lead time")
        if float(aged_v.get(cat, 0)) > 0:
            flags.append(f"Rs {float(aged_v.get(cat, 0)):,.0f} aged stock")
        if float(lost.get(cat, 0)) > 0:
            flags.append(f"Rs {float(lost.get(cat, 0)):,.0f} sales lost to current stockouts")
        rows.append(dict(category=cat, sales_28d=c["sales"], yoy_pct=c.get("yoy_pct"), like_for_like_pct=lfl,
                         verdict=verdict, margin_pct=c.get("margin_pct"), margin_last_year_pct=c.get("margin_last_year_pct"),
                         margin_vs_target_pp=None if c.get("margin_pct") is None else round(c["margin_pct"] - target, 1),
                         days_of_cover=None if doc is None else round(doc), stock_value_at_cost=round(float(cover.loc[cat, "stock_value"])) if cat in cover.index else 0,
                         aged_stock_value=round(float(aged_v.get(cat, 0))), stockout_lost_sales=round(float(lost.get(cat, 0))),
                         challenges="; ".join(flags) or "none"))
    return pd.DataFrame(rows).sort_values("sales_28d", ascending=False).reset_index(drop=True)


def business_review(conn, client) -> dict:
    """The owner's one-page review: growth, fair month-on-month, margin vs target, categories, challenges."""
    from .margin import month_margin
    as_of = _as_of(conn)
    df = daily_sales(conn)
    ev = event_map(client.events())
    m0 = as_of[:8] + "01"
    mtd = compare(df, ev, m0, as_of)
    l28 = compare(df, ev, (date.fromisoformat(as_of) - timedelta(days=27)).isoformat(), as_of)
    mon = monthly(conn, client)
    last_full = mon[~mon["partial"]].iloc[-1].to_dict() if (~mon["partial"]).any() else {}
    cards = category_scorecard(conn, client)
    mm = month_margin(conn, as_of)
    challenges = [f"{r['category']}: {r['challenges']}" for _, r in cards.iterrows() if r["challenges"] != "none"]
    if not mm["on_track"]:
        challenges.insert(0, f"Month margin projected {mm['projected_month_margin_pct']}% vs {mm['margin_target_pct']:.0f}% "
                             f"target (Rs {mm['projected_gap_to_target_inr']:,.0f} short). {mm['levers'][0]}")
    return dict(as_of=as_of, month_to_date=mtd, last_28_days=l28, last_full_month=last_full, month_margin=mm,
                growing=list(cards.loc[cards["verdict"] == "growing", "category"]),
                flat=list(cards.loc[cards["verdict"] == "flat", "category"]),
                declining=list(cards.loc[cards["verdict"] == "declining", "category"]),
                categories=cards, months=mon, challenges=challenges,
                definitions="Sales ex-GST before refunds. Like for like = average per normal day, festive and sale days "
                            "left out in both years. Month on month only between months of the same kind.")
