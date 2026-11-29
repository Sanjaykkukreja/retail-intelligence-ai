"""Sales and margin KPIs over the last 28 days."""
from __future__ import annotations

from ..metrics import sales
from ..metrics.common import as_of, context, shift
from ..platform.registry import kpi


def _summary(conn) -> dict:
    a = as_of(conn)
    return sales.summary(conn, shift(a, -27), a)


@kpi("net_revenue_28d", "Net sales, last 28 days (ex-GST)", "inr", "up")
def net_revenue_28d(conn):
    return _summary(conn)["net_revenue"]


@kpi("gross_margin_pct_28d", "Gross margin, last 28 days", "pct", "up")
def gross_margin_pct_28d(conn):
    return _summary(conn)["gross_margin_pct"]


@kpi("avg_discount_pct_28d", "Average discount, last 28 days", "pct", "down")
def avg_discount_pct_28d(conn):
    return _summary(conn)["discount_pct"]


@kpi("refunds_28d", "Refunds, last 28 days (ex-GST)", "inr", "down")
def refunds_28d(conn):
    return _summary(conn)["refunds"]


@kpi("leakage_shortfall_28d", "Margin lost to heavy discounts, last 28 days", "inr", "down")
def leakage_shortfall_28d(conn):
    """Shortfall versus the target gross margin on SKUs sold at 25%+ discount."""
    a = as_of(conn)
    lk = sales.discount_leakage(conn, shift(a, -27), a, context(conn)["gross_margin_target_pct"])
    return float(lk["shortfall_vs_target_inr"].sum()) if len(lk) else 0.0


@kpi("unapproved_discount_cost_28d", "Margin lost to unapproved discounts, last 28 days", "inr", "down")
def unapproved_discount_cost_28d(conn):
    """Shortfall vs the per-sale margin rule on discounts deeper than any approved offer."""
    from ..metrics.margin import discount_compliance
    a = as_of(conn)
    return discount_compliance(conn, shift(a, -27), a)["totals"].get("unapproved_shortfall_inr", 0.0)


@kpi("approved_markdown_cost_28d", "Planned cost of approved markdowns, last 28 days", "inr", "down")
def approved_markdown_cost_28d(conn):
    from ..metrics.margin import discount_compliance
    a = as_of(conn)
    return discount_compliance(conn, shift(a, -27), a)["totals"].get("approved_markdown_cost_inr", 0.0)


@kpi("mtd_margin_pct", "Gross margin, month to date", "pct", "up")
def mtd_margin_pct(conn):
    from ..metrics.margin import month_margin
    return month_margin(conn)["mtd_margin_pct"]


@kpi("month_margin_gap", "Projected month-end gap to margin target", "inr", "down")
def month_margin_gap(conn):
    """Rupees of gross margin the month is projected to fall short of target (negative = ahead)."""
    from ..metrics.margin import month_margin
    return month_margin(conn)["projected_gap_to_target_inr"]


@kpi("aged_stock_value", "Aged stock at cost (above markdown threshold)", "inr", "down")
def aged_stock_value(conn):
    from ..metrics.margin import aged_stock_markdowns
    from ..platform.catalog import load_client
    a = aged_stock_markdowns(conn, load_client().policy_for)
    return float(a["stock_value_at_cost"].sum()) if len(a) else 0.0
