"""Core tables for customer care and purchasing (built only when those sources were loaded).

fact_tickets          one row per CRM ticket: clean order number, hours to first reply, open / over-SLA flags
fact_purchase_orders  one row per open PO line, mapped to the master SKU, with days late against the promised date
"""
from __future__ import annotations

import pandas as pd

from .. import db
from ..metrics.common import as_of as _as_of, context


def build_ops(conn) -> dict:
    out = {}
    as_of = _as_of(conn)
    now = pd.Timestamp(as_of) + pd.Timedelta(hours=18)
    if db.table_exists(conn, "raw_crm_tickets"):
        t = db.read(conn, "select * from raw_crm_tickets")
        t["order_ref"] = t["order_ref"].str.strip().str.upper().replace("", None)
        created = pd.to_datetime(t["created_at"])
        first = pd.to_datetime(t["first_response_at"].replace("", None))
        t["created_date"] = created.dt.date.astype(str)
        t["hours_to_first_response"] = ((first - created).dt.total_seconds() / 3600).round(1)
        t["age_hours"] = ((now - created).dt.total_seconds() / 3600).round(1)
        t["is_open"] = (t["status"] == "open").astype(int)
        sla = float(context(conn)["ticket_first_response_sla_hours"])
        t["over_sla"] = ((t["is_open"] == 1) & first.isna() & (t["age_hours"] > sla)).astype(int)
        cols = ["ticket_id", "created_at", "created_date", "channel", "customer_id", "order_ref", "category", "priority",
                "status", "first_response_at", "closed_at", "hours_to_first_response", "age_hours", "is_open", "over_sla", "subject"]
        db.write(conn, t[cols], "fact_tickets")
        out["fact_tickets"] = len(t)
    if db.table_exists(conn, "raw_purchase_orders"):
        p = db.read(conn, "select * from raw_purchase_orders")
        m = db.read(conn, "select source_code as wms_sku, master_sku_id from sku_map where system='wms' and status='accepted'")
        p = p.merge(m, on="wms_sku", how="left").merge(
            db.read(conn, "select master_sku_id, name, category from dim_product"), on="master_sku_id", how="left")
        for c in ("qty", "received_qty"):
            p[c] = pd.to_numeric(p[c], errors="coerce").fillna(0).astype(int)
        p["unit_cost"] = pd.to_numeric(p["unit_cost"], errors="coerce")
        late = (pd.Timestamp(as_of) - pd.to_datetime(p["promised_date"])).dt.days
        p["days_late"] = late.where((p["status"] == "open") & (late > 0), 0).astype(int)
        p["open_qty"] = (p["qty"] - p["received_qty"]).clip(lower=0).where(p["status"] == "open", 0)
        cols = ["po_no", "vendor_id", "vendor_name", "po_date", "promised_date", "master_sku_id", "name", "category",
                "qty", "received_qty", "open_qty", "unit_cost", "status", "days_late"]
        db.write(conn, p[cols], "fact_purchase_orders")
        out["fact_purchase_orders"] = len(p)
    conn.commit()
    return out


def build_commercial(conn) -> dict:
    """fact_offers (approved offers: client register + markdowns approved in this app) and fact_category_history
    (prior-year daily sales by category, used only for dates before the first order in the order data)."""
    out = {}
    conn.execute("""create table if not exists offers_app (offer_id text, name text, scope text, scope_value text,
                    max_discount_pct real, start text, "end" text, reason text, approved_by text, approved_on text,
                    action_id integer)""")
    parts = []
    if db.table_exists(conn, "raw_approved_offers"):
        r = db.read(conn, "select offer_id, name, scope, scope_value, max_discount_pct, start, \"end\", reason, "
                          "approved_by, approved_on from raw_approved_offers")
        parts.append(r.assign(source="register"))
    a = db.read(conn, "select offer_id, name, scope, scope_value, max_discount_pct, start, \"end\", reason, approved_by, "
                      "approved_on from offers_app")
    parts.append(a.assign(source="approved in app"))
    offers = pd.concat(parts, ignore_index=True)
    offers["max_discount_pct"] = pd.to_numeric(offers["max_discount_pct"], errors="coerce")
    db.write(conn, offers, "fact_offers")
    out["fact_offers"] = len(offers)
    if db.table_exists(conn, "raw_category_history"):
        h = db.read(conn, "select * from raw_category_history")
        for c in ("sales_ex_gst", "gross_margin", "units"):
            h[c] = pd.to_numeric(h[c], errors="coerce")
        db.write(conn, h[["date", "category", "sales_ex_gst", "gross_margin", "units"]], "fact_category_history")
        out["fact_category_history"] = len(h)
    conn.commit()
    return out
