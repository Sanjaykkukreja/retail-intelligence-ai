"""Standard work lists for orders, complaints and purchasing."""
from __future__ import annotations

import pandas as pd

from .. import db
from ..metrics import customer, replenishment
from ..metrics.common import context
from ..metrics.orders import order_list
from ..platform.registry import worklist


@worklist("stuck_orders", "Paid orders not dispatched past the stuck-order rule", key="order_ref")
def stuck_orders(conn, client):
    r = order_list(conn, "not_dispatched", min_age_days=int(context(conn)["stuck_after_days"]), limit=10_000)
    return r["orders_list"][["order_ref", "order_date", "age_days", "payment_mode", "value_ex_gst", "units"]]


@worklist("unbilled_shipments", "Shipments with no invoice in billing", key="order_ref_n")
def unbilled_shipments(conn, client):
    return db.read(conn, "select order_ref_n, wms_status, in_web from order_xref where dispatched_not_billed = 1")


@worklist("open_complaints", "Open customer tickets", key="ticket_id")
def open_complaints(conn, client):
    r = customer.ticket_list(conn, "open", limit=10_000)
    return r.get("tickets_list", pd.DataFrame())


@worklist("complaints_on_stuck_orders", "Open complaints about orders stuck in the warehouse", key="ticket_id")
def complaints_on_stuck_orders(conn, client):
    t = customer.tickets(conn)
    if t.empty:
        return t
    x = db.read(conn, "select order_ref_n as order_ref, order_date from order_xref where paid_not_dispatched = 1")
    j = t[(t["status"] == "open")].merge(x, on="order_ref", how="inner")
    return j[["ticket_id", "order_ref", "order_date", "category", "channel", "age_hours", "over_sla", "subject"]]


@worklist("overdue_pos", "Purchase orders past the vendor's promised date", key="po_no")
def overdue_pos(conn, client):
    return replenishment.overdue_purchase_orders(conn)


@worklist("reorder_at_risk", "SKUs that run out before a new order could arrive", key="master_sku_id")
def reorder_at_risk(conn, client):
    p = replenishment.reorder_plan(conn, client.policy_for)
    return p[p["at_risk_before_arrival"]] if not p.empty else p


@worklist("reorder_all", "Every SKU at or below its reorder point", key="master_sku_id")
def reorder_all(conn, client):
    return replenishment.reorder_plan(conn, client.policy_for)
