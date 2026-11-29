"""Growth KPIs: are we growing against last year, fairly compared."""
from __future__ import annotations

from ..platform.registry import kpi


def _review(conn):
    from ..metrics import business_review as br
    from ..platform.catalog import load_client
    return br, load_client()


@kpi("yoy_growth_mtd_pct", "Sales vs same days last year, month to date", "pct", "up")
def yoy_growth_mtd_pct(conn):
    """Calendar growth: this month so far vs the same dates 364 days earlier (festive shifts not removed)."""
    from datetime import date, timedelta
    from ..metrics.common import as_of
    br, cl = _review(conn)
    a = as_of(conn)
    return br.compare(br.daily_sales(conn), br.event_map(cl.events()), a[:8] + "01", a)["yoy_pct"]


@kpi("lfl_growth_28d_pct", "Like-for-like growth, last 28 days (normal days)", "pct", "up")
def lfl_growth_28d_pct(conn):
    """Average sales per normal day vs the same days last year, festive and sale days left out in both."""
    from datetime import date, timedelta
    from ..metrics.common import as_of
    br, cl = _review(conn)
    a = as_of(conn)
    s = (date.fromisoformat(a) - timedelta(days=27)).isoformat()
    return br.compare(br.daily_sales(conn), br.event_map(cl.events()), s, a)["like_for_like_pct"]


@kpi("declining_categories", "Categories declining like for like", "count", "down")
def declining_categories(conn):
    br, cl = _review(conn)
    sc = br.category_scorecard(conn, cl)
    return int((sc["verdict"] == "declining").sum())
