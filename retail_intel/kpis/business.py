"""P&L and customer KPIs (last 28 days)."""
from __future__ import annotations

from .. import db
from ..metrics import customers, pnl
from ..metrics.common import as_of, shift
from ..platform.registry import kpi


def _p(conn):
    from ..platform.catalog import load_client
    t = as_of(conn)
    return pnl.summary(conn, shift(t, -27), t, load_client())


@kpi("ebitda_pct_28d", "EBITDA, last 28 days (% of net sales)", "pct", "up")
def ebitda_pct_28d(conn):
    if not (db.table_exists(conn, "fact_ad_spend") and db.table_exists(conn, "fact_opex")):
        return None
    return _p(conn).get("ebitda_pct")


@kpi("cm2_pct_28d", "Contribution after marketing, last 28 days (%)", "pct", "up")
def cm2_pct_28d(conn):
    return _p(conn).get("cm2_pct") if db.table_exists(conn, "fact_ad_spend") else None


@kpi("marketing_roas_28d", "Return on ad spend, last 28 days", "x", "up")
def marketing_roas_28d(conn):
    return _p(conn).get("marketing_roas") if db.table_exists(conn, "fact_ad_spend") else None


@kpi("repeat_order_pct_28d", "Website orders from returning customers, last 28 days", "pct", "up")
def repeat_order_pct_28d(conn):
    t = as_of(conn)
    return customers.summary(conn, shift(t, -27), t).get("repeat_order_pct")


@kpi("new_customers_28d", "New website customers, last 28 days", "count", "up")
def new_customers_28d(conn):
    t = as_of(conn)
    return customers.summary(conn, shift(t, -27), t).get("new_customers")
