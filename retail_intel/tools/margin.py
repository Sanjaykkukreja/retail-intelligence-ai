"""Margin control tools: discount compliance against approved offers, the month vs target, aged-stock markdowns."""
from __future__ import annotations

from ..metrics import margin
from ..platform.registry import tool

D = {"type": "string", "description": "ISO date, YYYY-MM-DD"}


@tool("discount_compliance", "Deep discounts in a period checked against the APPROVED OFFERS register (festive sales, "
      "clearance, near-expiry and markdowns approved in this app): per SKU approved / deeper than approved / not "
      "approved, with the margin shortfall. Only unapproved ones are leakage; approved ones are a planned cost.",
      {"start": D, "end": D, "only_unapproved": {"type": "boolean", "description": "list only SKUs not approved or "
                                                  "deeper than approved"}}, ["start", "end"])
def discount_compliance(conn, start, end, only_unapproved=False):
    r = margin.discount_compliance(conn, start, end)
    if only_unapproved and len(r["skus"]):
        r["skus"] = r["skus"][r["skus"]["status"] != "approved"].reset_index(drop=True)
    return r


@tool("month_margin_status", "This month's margin so far vs the monthly target, the projected month-end margin, the gap "
      "in rupees, and the levers (e.g. what unapproved discounts cost).")
def month_margin_status(conn):
    return margin.month_margin(conn)


@tool("aged_stock_markdowns", "Aged stock (days of cover above the category's markdown threshold) with a suggested "
      "discount capped by the margin floor, expected units cleared in 30 days, cash released, and any approved offer.")
def aged_stock_markdowns(conn):
    from ..platform.catalog import load_client
    return margin.aged_stock_markdowns(conn, load_client().policy_for)
