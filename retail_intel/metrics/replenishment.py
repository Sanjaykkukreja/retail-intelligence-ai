"""Reorder planning and vendor follow-up. Pure Python rules on the owner's inventory policy; no AI involved.

For each SKU (daily demand = the 28-day sales rate):
  on order            open PO quantity not yet received
  reorder point       demand x (lead time + safety stock days)
  target stock        demand x (lead time + review days + safety stock days)
  reorder when        on hand + on order <= reorder point
  order quantity      target - (on hand + on order), at least the MOQ, rounded up to the case pack
  runs out on         today + on hand / demand
  at risk             runs out before an order placed today could arrive (expedite, or tell customers)
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import pandas as pd

from .. import db
from . import inventory
from .common import as_of as _as_of


def open_purchase_orders(conn) -> pd.DataFrame:
    if not db.table_exists(conn, "fact_purchase_orders"):
        return pd.DataFrame(columns=["po_no", "vendor_id", "vendor_name", "master_sku_id", "name", "open_qty",
                                     "promised_date", "days_late"])
    return db.read(conn, "select * from fact_purchase_orders where status = 'open'")


def supply_status(conn, master_sku_id: str, units_per_day: float, as_of: str | None = None,
                  vendors: dict | None = None) -> dict:
    """What is already on its way for one product: the open purchase order (or production order), who supplies it,
    when it is due, whether it is late, and how many days of sales it covers. Used before telling anyone to 'order'."""
    as_of = as_of or _as_of(conn)
    po = open_purchase_orders(conn)
    po = po[po["master_sku_id"].astype(str) == str(master_sku_id)] if len(po) else po
    out = dict(has_po=bool(len(po)))
    rate = units_per_day                                  # all channels: they restock from the same stock
    if len(po):
        p = po.sort_values("promised_date").iloc[0]
        vendor = (vendors or {}).get(str(p.get("vendor_id")), {})
        qty = float(po["open_qty"].sum())
        out.update(po_no=str(p["po_no"]), vendor_id=str(p.get("vendor_id", "")),
                   vendor=str(p.get("vendor_name") or vendor.get("name", "")),
                   supply=vendor.get("supply", "vendor"), promised=str(p["promised_date"])[:10],
                   days_late=int(max(0, (pd.Timestamp(as_of) - pd.Timestamp(p["promised_date"])).days)),
                   days_to_arrival=int(max(0, (pd.Timestamp(p["promised_date"]) - pd.Timestamp(as_of)).days)),
                   open_qty=qty, covers_days=round(qty / rate, 1) if rate else None,
                   unit_cost=float(p.get("unit_cost") or 0), n_pos=int(len(po)))
    return out


def overdue_purchase_orders(conn) -> pd.DataFrame:
    """Open POs whose promised date has passed, with the SKU's stock now: the vendor follow-up list."""
    po = open_purchase_orders(conn)
    po = po[po["days_late"] > 0]
    if po.empty:
        return po
    pos = inventory.position(conn)[["master_sku_id", "on_hand", "run_rate", "days_of_supply"]]
    out = po.merge(pos, on="master_sku_id", how="left")
    out["out_of_stock_now"] = out["on_hand"].fillna(0) <= 0
    out["lost_units_per_day"] = out["run_rate"].where(out["out_of_stock_now"], 0).round(1)
    cols = ["po_no", "vendor_id", "vendor_name", "master_sku_id", "name", "open_qty", "promised_date", "days_late",
            "on_hand", "days_of_supply", "out_of_stock_now", "lost_units_per_day"]
    return out[cols].sort_values(["out_of_stock_now", "days_late"], ascending=[False, False]).round(1)


def reorder_plan(conn, policy_for, as_of: str | None = None, include_all: bool = False) -> pd.DataFrame:
    """policy_for(category) -> dict with lead_time_days, safety_stock_days, review_days, moq_units, case_pack,
    min_daily_demand, vendor. Returns the SKUs to reorder now (or every SKU with include_all)."""
    as_of = as_of or _as_of(conn)
    today = date.fromisoformat(as_of)
    pos = inventory.position(conn, as_of)          # has name, category, avg_unit_cost, on_hand, run_rate
    oo = open_purchase_orders(conn).groupby("master_sku_id")["open_qty"].sum().rename("on_order")
    pos = pos.merge(oo, on="master_sku_id", how="left")
    pos["on_order"] = pos["on_order"].fillna(0)
    rows = []
    for _, r in pos.iterrows():
        pol = policy_for(r["category"])
        demand = float(r["run_rate"] or 0)
        if demand < float(pol.get("min_daily_demand", 0.2)):
            continue
        lt, ss, rv = int(pol["lead_time_days"]), int(pol["safety_stock_days"]), int(pol["review_days"])
        on_hand, on_order = float(r["on_hand"]), float(r["on_order"])
        rop = demand * (lt + ss)
        target = demand * (lt + rv + ss)
        position = on_hand + on_order
        need = target - position
        reorder = position <= rop and need > 0
        pack, moq = int(pol["case_pack"]), int(pol["moq_units"])
        qty = max(moq, math.ceil(need / pack) * pack) if reorder else 0
        runs_out = today + timedelta(days=int(on_hand / demand)) if demand > 0 else None
        arrival = today + timedelta(days=lt)
        at_risk = runs_out is not None and runs_out < arrival and on_order < demand * lt
        if not (reorder or include_all):
            continue
        unit_cost = float(r["avg_unit_cost"] or 0)
        why = (f"{on_hand:.0f} on hand + {on_order:.0f} on order covers {position / demand:.0f} days; "
               f"reorder point is {lt + ss} days ({lt} lead + {ss} safety)")
        rows.append(dict(master_sku_id=r["master_sku_id"], name=r["name"], category=r["category"], vendor_id=pol.get("vendor"),
                         daily_demand=round(demand, 2), on_hand=on_hand, on_order=on_order, reorder_point=round(rop),
                         target_stock=round(target), order_qty=int(qty), unit_cost=round(unit_cost, 2),
                         order_value=round(qty * unit_cost, 2), runs_out_on=None if runs_out is None else runs_out.isoformat(),
                         arrives_if_ordered_today=arrival.isoformat(), at_risk_before_arrival=bool(at_risk),
                         sales_at_stake_per_day=round(demand * float(r.get("mrp") or unit_cost), 0),
                         reorder_now=bool(reorder), why=why))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # biggest money first: items that will run out before a new order lands, then by sales at stake per day
    return df.sort_values(["at_risk_before_arrival", "sales_at_stake_per_day"], ascending=[False, False]).reset_index(drop=True)


def po_lines_by_vendor(plan: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Group a reorder plan into one draft PO per vendor (the lines a PO file carries)."""
    if plan.empty:
        return {}
    plan = plan[plan["order_qty"] > 0]
    cols = ["master_sku_id", "name", "order_qty", "unit_cost", "order_value", "runs_out_on", "at_risk_before_arrival",
            "sales_at_stake_per_day"]
    return {v: g[cols].reset_index(drop=True) for v, g in plan.groupby("vendor_id")}
