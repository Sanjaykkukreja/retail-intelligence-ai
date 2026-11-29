"""Customers and the website funnel. Only website orders carry a customer id: marketplaces and quick commerce do not
share who bought (their settlement reports have orders, not shoppers), so customer numbers are website numbers.

    active customers   customers with at least one paid order in the month
    new                first paid order ever in that month (from the first month of data; the first months
                       overstate 'new' because earlier orders are not in the data)
    returning          ordered before and ordered again in the month
    repeat rate        share of the month's orders placed by returning customers
    retention          of the customers first seen in a month (a cohort), the share who ordered again 1, 2, 3 and 6
                       months later
    funnel             sessions -> product views -> add to cart -> checkout -> orders (GA4-style daily totals)
"""
from __future__ import annotations

import pandas as pd

from .. import db

SITE = "coalesce(channel, 'website') = 'website'"


def _orders(conn, end: str | None = None) -> pd.DataFrame:
    """Website orders up to `end`, each with its customer's first order date. A customer's first order is the same
    whatever the end date, so all orders are read once (remembered until the data changes) and then cut."""
    from .common import data_memo
    o = data_memo(conn, ("website_orders",), lambda: _all_orders(conn))
    return o if end is None else o[o["order_date"] <= end].reset_index(drop=True)


def _all_orders(conn, end: str | None = None) -> pd.DataFrame:
    o = db.read(conn, f"""select order_ref, min(order_date) as order_date, max(customer_id) as customer_id,
                                 sum(net_revenue) as value
                          from fact_order_line where recognized = 1 and {SITE} and customer_id <> ''
                            and (? is null or order_date <= ?)
                          group by order_ref""", (end, end))
    o["month"] = o["order_date"].str[:7]
    first = o.groupby("customer_id")["order_date"].min().rename("first_date")
    o = o.join(first, on="customer_id")
    o["first_month"] = o["first_date"].str[:7]
    o["is_new_order"] = o["order_date"] == o["first_date"]
    return o


def monthly(conn, end: str | None = None) -> pd.DataFrame:
    """Per month: active, new and returning customers, orders, repeat rate, revenue from new vs returning, AOV."""
    o = _orders(conn, end)
    if o.empty:
        return pd.DataFrame()
    rows = []
    for m, g in o.groupby("month"):
        new_c = g.loc[g["first_month"] == m, "customer_id"].nunique()
        act = g["customer_id"].nunique()
        rep_orders = g[~g["is_new_order"]]
        rows.append(dict(month=m, active_customers=act, new_customers=new_c, returning_customers=act - new_c,
                         orders=len(g), repeat_order_pct=round(100 * len(rep_orders) / len(g), 1),
                         revenue_new=round(float(g.loc[g["is_new_order"], "value"].sum()), 0),
                         revenue_returning=round(float(rep_orders["value"].sum()), 0),
                         aov=round(float(g["value"].sum() / len(g)), 0),
                         orders_per_customer=round(len(g) / act, 2)))
    return pd.DataFrame(rows)


def summary(conn, start: str, end: str) -> dict:
    """A period: customers who ordered, how many were new, repeat rate, orders per customer, revenue per customer,
    and the share of all customers so far who have ordered more than once."""
    o = _orders(conn, end)
    p = o[(o["order_date"] >= start) & (o["order_date"] <= end)]
    if p.empty:
        return {}
    cust = p["customer_id"].nunique()
    new = p.loc[p["first_date"] >= start, "customer_id"].nunique()
    n_orders = o.groupby("customer_id").size()
    return dict(start=start, end=end, customers=int(cust), new_customers=int(new), returning_customers=int(cust - new),
                orders=int(len(p)), repeat_order_pct=round(100 * float((~p["is_new_order"]).mean()), 1),
                orders_per_customer=round(len(p) / cust, 2), revenue_per_customer=round(float(p["value"].sum() / cust), 0),
                customers_all_time=int(len(n_orders)),
                ordered_twice_or_more_pct=round(100 * float((n_orders >= 2).mean()), 1),
                note="Website customers only: marketplaces and quick commerce do not share who bought.")


def cohorts(conn, end: str | None = None, months_after=(1, 2, 3, 6)) -> pd.DataFrame:
    """Each month's new customers and the share who ordered again N months later (blank when not enough time has
    passed). The first month of data is left out: its 'new' customers include old ones."""
    o = _orders(conn, end)
    if o.empty:
        return pd.DataFrame()
    per = pd.PeriodIndex(o["month"], freq="M")
    o["k"] = (per - pd.PeriodIndex(o["first_month"], freq="M")).map(lambda x: x.n)
    last = per.max()
    rows = []
    for fm, g in o.groupby("first_month"):
        if fm == o["month"].min():
            continue
        size = g.loc[g["k"] == 0, "customer_id"].nunique()
        r = dict(cohort=fm, new_customers=size)
        for k in months_after:
            ok = (pd.Period(fm, "M") + k) <= last
            r[f"month_{k}_pct"] = round(100 * g.loc[g["k"] == k, "customer_id"].nunique() / size, 1) if ok and size else None
        rows.append(r)
    return pd.DataFrame(rows)


def funnel_monthly(conn, end: str | None = None) -> pd.DataFrame:
    """Website funnel per month: sessions, product views, add to cart, checkouts, orders, and the step rates."""
    if not db.table_exists(conn, "fact_web_daily"):
        return pd.DataFrame()
    w = db.read(conn, """select substr(date, 1, 7) as month, sum(views) as product_views, sum(atc) as add_to_cart,
                                sum(checkouts) as checkouts from fact_web_daily where (? is null or date <= ?)
                         group by 1""", (end, end)).set_index("month")
    s = db.read(conn, "select substr(date, 1, 7) as month, sum(sessions) as sessions from fact_web_sessions "
                      "where (? is null or date <= ?) group by 1", (end, end)).set_index("month")
    o = db.read(conn, f"""select substr(order_date, 1, 7) as month, count(distinct order_ref) as orders
                          from fact_order_line where recognized = 1 and {SITE} and (? is null or order_date <= ?)
                          group by 1""", (end, end)).set_index("month")
    f = s.join(w, how="outer").join(o, how="left").fillna(0).astype(int).reset_index()
    f["view_to_cart_pct"] = (100 * f["add_to_cart"] / f["product_views"].where(f["product_views"] > 0)).round(1)
    f["cart_to_checkout_pct"] = (100 * f["checkouts"] / f["add_to_cart"].where(f["add_to_cart"] > 0)).round(1)
    f["checkout_to_order_pct"] = (100 * f["orders"] / f["checkouts"].where(f["checkouts"] > 0)).round(1)
    f["conversion_pct"] = (100 * f["orders"] / f["sessions"].where(f["sessions"] > 0)).round(2)
    return f
