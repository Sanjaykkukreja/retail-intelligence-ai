"""Customer care metrics on CRM tickets, joined to what actually happened to each order.

complaint_drivers is the cross-system view no single tool has: for each complaint it looks up the order in billing
and the warehouse and names the real cause (stuck in the warehouse, delivery failed, refund pending, product issue).
"""
from __future__ import annotations

import pandas as pd

from .. import db
from .common import as_of as _as_of

CATEGORY_LABEL = {
    "where_is_my_order": "Where is my order", "delivery_failed": "Delivery failed", "damaged_product": "Damaged product",
    "wrong_shade": "Wrong shade", "refund_pending": "Refund pending", "product_query": "Product question",
    "out_of_stock_query": "Asking when an item is back",
}


def has_tickets(conn) -> bool:
    return db.table_exists(conn, "fact_tickets")


def tickets(conn) -> pd.DataFrame:
    return db.read(conn, "select * from fact_tickets") if has_tickets(conn) else pd.DataFrame()


def ticket_list(conn, status: str = "open", category: str | None = None, over_sla_only: bool = False,
                start: str | None = None, end: str | None = None, group_by: str | None = None, limit: int = 25) -> dict:
    t = tickets(conn)
    if t.empty:
        return dict(tickets=0, note="no CRM data connected")
    if status in ("open", "closed"):
        t = t[t["status"] == status]
    if category:
        t = t[t["category"] == category]
    if over_sla_only:
        t = t[t["over_sla"] == 1]
    if start:
        t = t[t["created_date"] >= start]
    if end:
        t = t[t["created_date"] <= end]
    out = dict(tickets=int(len(t)), over_sla=int(t["over_sla"].sum()), as_of=_as_of(conn),
               median_hours_to_first_reply=None if t["hours_to_first_response"].dropna().empty
               else float(t["hours_to_first_response"].median()))
    if group_by in ("category", "channel", "status", "created_date"):
        g = t.groupby(group_by).agg(tickets=("ticket_id", "size"), over_sla=("over_sla", "sum")).reset_index()
        if group_by == "category":
            g["label"] = g["category"].map(CATEGORY_LABEL)
        out["groups"] = g.sort_values("tickets", ascending=False)
    else:
        cols = ["ticket_id", "created_at", "channel", "order_ref", "category", "priority", "status", "age_hours",
                "over_sla", "subject"]
        out["tickets_list"] = t.sort_values("created_at", ascending=False)[cols].head(limit)
    return out


def complaint_drivers(conn, status: str = "open") -> dict:
    """Why customers are complaining, from the order's real state across billing and the warehouse."""
    t = tickets(conn)
    if t.empty:
        return dict(tickets=0, note="no CRM data connected")
    if status in ("open", "closed"):
        t = t[t["status"] == status]
    x = db.read(conn, "select order_ref_n as order_ref, paid_not_dispatched, wms_status, in_billing from order_xref")
    j = t.merge(x, on="order_ref", how="left")

    def cause(r):
        if r["category"] == "out_of_stock_query":
            return "item out of stock (no order yet)"
        if pd.isna(r["order_ref"]):
            return "no order linked"
        if r["paid_not_dispatched"] == 1:
            return "order stuck in warehouse (paid, not dispatched)"
        if r["wms_status"] == "RTO":
            return "delivery failed (returned to origin)"
        if r["category"] in ("damaged_product", "wrong_shade"):
            return "product or packing issue"
        if r["category"] == "refund_pending":
            return "refund pending"
        return "question, no order problem found"

    j["cause"] = j.apply(cause, axis=1)
    g = j.groupby("cause").agg(tickets=("ticket_id", "size"), over_sla=("over_sla", "sum"),
                               sample_orders=("order_ref", lambda s: ", ".join(s.dropna().astype(str).head(5)))).reset_index()
    owner = {"order stuck in warehouse (paid, not dispatched)": "revenue_assurance",
             "item out of stock (no order yet)": "replenishment", "delivery failed (returned to origin)": "revenue_assurance",
             "refund pending": "revenue_assurance", "product or packing issue": "margin_control"}
    g["who_can_fix_it"] = g["cause"].map(owner).fillna("customer_care")
    return dict(tickets=int(len(j)), as_of=_as_of(conn), drivers=g.sort_values("tickets", ascending=False),
                stuck_order_refs=sorted(j.loc[j["cause"].str.startswith("order stuck"), "order_ref"].dropna().unique().tolist()))
