"""Business review tools for the chief of staff: growth vs last year, fair month on month, category health."""
from __future__ import annotations

from ..metrics import business_review as br
from ..platform.registry import tool


def _client():
    from ..platform.catalog import load_client
    return load_client()


@tool("business_review", "The owner's business review: month to date and last 28 days vs the same dates last year "
      "(calendar growth AND like-for-like growth on normal days, festive and sale days left out), month by month with "
      "month-on-month shown only between comparable months (not festive vs normal), the month's margin vs target, "
      "which categories are growing / flat / declining, and the challenges in each.")
def business_review(conn):
    return br.business_review(conn, _client())


@tool("category_scorecard", "Per category health: sales, growth vs last year (calendar and like for like), verdict "
      "(growing / flat / declining), gross margin vs target and vs last year, days of cover, stock value, aged stock, "
      "sales lost to current stockouts, and the challenges in words.",
      {"days": {"type": "integer", "description": "window in days (default 28)"}})
def category_scorecard(conn, days=28):
    return br.category_scorecard(conn, _client(), int(days or 28))


@tool("monthly_trend", "Month by month sales and margin with each month's status (festive / sale / normal), growth vs "
      "the same month last year (with a note when the festive calendar shifted), and month on month per day only "
      "when both months are of the same kind.")
def monthly_trend(conn):
    return br.monthly(conn, _client())
