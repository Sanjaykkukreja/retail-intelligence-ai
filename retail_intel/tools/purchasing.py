"""Reorder planning and vendor follow-up tools."""
from __future__ import annotations

from ..metrics import replenishment
from ..platform.registry import tool


def _policy():
    from ..platform.catalog import load_client
    return load_client().policy_for


@tool("reorder_plan", "What to reorder now and how much, from the owner's inventory policy (lead time, safety stock, "
      "review period, MOQ, case pack) and open POs: run-out date, whether it runs out before a new order could arrive, "
      "order quantity and value, grouped by vendor if asked.",
      {"vendor_id": {"type": "string"}, "at_risk_only": {"type": "boolean"}, "limit": {"type": "integer"}})
def reorder_plan(conn, vendor_id=None, at_risk_only=False, limit=20):
    p = replenishment.reorder_plan(conn, _policy())
    if p.empty:
        return dict(skus_to_reorder=0)
    if vendor_id:
        p = p[p["vendor_id"] == vendor_id]
    if at_risk_only:
        p = p[p["at_risk_before_arrival"]]
    by_vendor = p.groupby("vendor_id").agg(skus=("master_sku_id", "size"), units=("order_qty", "sum"),
                                           value=("order_value", "sum")).reset_index().round(0)
    return dict(skus_to_reorder=int(len(p)), at_risk_before_arrival=int(p["at_risk_before_arrival"].sum()),
                total_order_value=round(float(p["order_value"].sum()), 0), by_vendor=by_vendor,
                lines=p.drop(columns=["why"]).head(limit), list_truncated=len(p) > limit)


@tool("overdue_purchase_orders", "Open purchase orders past the vendor's promised delivery date, with days late and "
      "whether the SKU is out of stock now (the vendor follow-up list).")
def overdue_purchase_orders(conn):
    return replenishment.overdue_purchase_orders(conn)
