"""Synthetic CRM tickets and purchase orders for GlowBasket, built FROM the already-generated website, billing and
warehouse files (so every ticket and PO points at real orders and SKUs). Uses its own random seed, so adding this
step changes nothing in the existing data or tests.

Planted on purpose (recorded in ground_truth.json under "extras"):
  - customers chase orders that are stuck in the warehouse: "where is my order" tickets on ~70% of stuck orders
  - refunds and returns produce damaged / wrong-shade / refund-pending complaints
  - a set of open tickets have had NO first response for more than 24 hours (over SLA)
  - open purchase orders: some on time, several OVERDUE (promised date passed, nothing received), including one for
    the SKU that is out of stock right now (Niacinamide Face Wash): the vendor is late and customers are waiting
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 4242
STUCK_AFTER_DAYS = 4
TICKET_SLA_HOURS = 24
VENDORS = {   # category -> (vendor id, name). Contact details live in the client setup, not in data.
    "Skincare": ("V01", "Dermalab Contract Manufacturing"),
    "Haircare": ("V02", "Keratin Labs India"),
    "Makeup": ("V03", "Chroma Cosmetics"),
    "Bath & Body": ("V04", "Pure Suds Industries"),
    "Fragrance": ("V05", "Attar House Fragrances"),
}
LEAD_TIME_DAYS = {"Skincare": 21, "Haircare": 18, "Makeup": 28, "Bath & Body": 14, "Fragrance": 35}
CHANNELS = ["email", "whatsapp", "phone", "instagram"]
SUBJECTS = {
    "where_is_my_order": "Where is my order {o}? Paid {d} days ago",
    "delivery_failed": "Delivery failed for order {o}",
    "damaged_product": "Product arrived damaged (order {o})",
    "wrong_shade": "Wrong shade received in order {o}",
    "refund_pending": "Refund not received for order {o}",
    "product_query": "Question about product usage",
    "out_of_stock_query": "When will the Niacinamide Face Wash be back?",
}


def generate_extras(out_dir: str | Path, truth_dir: str | Path, as_of: str) -> dict:
    rng = np.random.default_rng(SEED)
    out_dir, truth_dir = Path(out_dir), Path(truth_dir)
    now = pd.Timestamp(as_of) + pd.Timedelta(hours=18)
    bill = pd.read_csv(out_dir / "billing" / "billing_invoices.csv")
    refunds = pd.read_csv(out_dir / "billing" / "billing_refunds.csv")
    wms = pd.read_csv(out_dir / "wms" / "wms_dispatch.csv")
    prods = pd.read_csv(out_dir / "wms" / "wms_products.csv")

    bill["ref"] = bill["order_ref"].astype(str).str.strip().str.upper()
    orders = bill.drop_duplicates("ref")[["ref", "customer_id", "invoice_ts", "status"]].copy()
    orders["ts"] = pd.to_datetime(orders["invoice_ts"])
    wms["ref"] = wms["order_ref"].astype(str).str.strip().str.upper()
    wstat = wms.drop_duplicates("ref").set_index("ref")["status"]
    orders["wms"] = orders["ref"].map(wstat)
    paid = orders[orders["status"] == "paid"]
    cutoff = pd.Timestamp(as_of) - pd.Timedelta(days=STUCK_AFTER_DAYS)
    stuck = paid[(paid["wms"].isna() | (paid["wms"] == "PENDING")) & (paid["ts"].dt.normalize() <= cutoff)]

    tickets = []

    def add(ref, cust, created, cat, prio="normal", status=None, days=0):
        age_h = (now - created).total_seconds() / 3600
        if status is None:
            status = "closed" if age_h > 24 * 10 or rng.random() < 0.75 else "open"
        first = None if status == "open" and rng.random() < 0.55 else created + pd.Timedelta(hours=float(rng.uniform(1, 20)))
        closed = created + pd.Timedelta(hours=float(rng.uniform(24, 120))) if status == "closed" else None
        if closed is not None and closed > now:
            closed, status = None, "open"
        tickets.append(dict(ticket_id=f"TK{len(tickets) + 1:06d}", created_at=created.strftime("%Y-%m-%d %H:%M:%S"),
                            channel=CHANNELS[int(rng.integers(len(CHANNELS)))], customer_id=cust, order_ref=ref,
                            category=cat, priority=prio, status=status,
                            first_response_at=None if first is None else first.strftime("%Y-%m-%d %H:%M:%S"),
                            closed_at=None if closed is None else closed.strftime("%Y-%m-%d %H:%M:%S"),
                            subject=SUBJECTS[cat].format(o=ref, d=days)))

    # 1. customers chase stuck orders (planted): ~70% open a "where is my order" ticket 5-9 days after paying
    stuck_with_ticket = []
    for _, o in stuck.iterrows():
        if rng.random() < 0.70:
            created = min(o["ts"] + pd.Timedelta(days=float(rng.uniform(5, 9))), now - pd.Timedelta(hours=2))
            add(o["ref"], o["customer_id"], created, "where_is_my_order", "high",
                status="open" if created > now - pd.Timedelta(days=30) else None, days=int((created - o["ts"]).days))
            stuck_with_ticket.append(o["ref"])
    # 2. failed deliveries (RTO): some customers ask
    rto = orders[orders["wms"] == "RTO"].sample(frac=0.12, random_state=SEED)
    for _, o in rto.iterrows():
        add(o["ref"], o["customer_id"], o["ts"] + pd.Timedelta(days=float(rng.uniform(4, 8))), "delivery_failed")
    # 3. returns and refunds
    cat_of = {"damaged": "damaged_product", "shade_mismatch": "wrong_shade"}
    cust_of = orders.set_index("ref")["customer_id"]
    refunds["ref"] = refunds["order_ref"].astype(str).str.strip().str.upper()
    for _, r in refunds.iterrows():
        rdate = pd.Timestamp(r["refund_date"])
        if r["reason"] in cat_of and rng.random() < 0.6:
            add(r["ref"], cust_of.get(r["ref"], "C000000"), rdate - pd.Timedelta(days=float(rng.uniform(1, 4))), cat_of[r["reason"]])
        elif rng.random() < 0.08:
            add(r["ref"], cust_of.get(r["ref"], "C000000"), rdate - pd.Timedelta(days=float(rng.uniform(3, 7))), "refund_pending")
    # 4. background product questions
    for _, o in orders.sample(frac=0.01, random_state=SEED + 1).iterrows():
        add(o["ref"], o["customer_id"], o["ts"] + pd.Timedelta(days=float(rng.uniform(0, 3))), "product_query", "low")
    # 5. the current stockout: customers asking when it is back (no order yet)
    for i in range(6):
        created = now - pd.Timedelta(hours=float(rng.uniform(3, 50)))
        tickets.append(dict(ticket_id=f"TK{len(tickets) + 1:06d}", created_at=created.strftime("%Y-%m-%d %H:%M:%S"),
                            channel="instagram" if i % 2 else "whatsapp", customer_id=f"C9{i:05d}", order_ref=None,
                            category="out_of_stock_query", priority="normal", status="open", first_response_at=None,
                            closed_at=None, subject=SUBJECTS["out_of_stock_query"]))
    tk = pd.DataFrame(tickets)
    tk = tk[pd.to_datetime(tk["created_at"]) <= now].sort_values("created_at").reset_index(drop=True)
    tk["ticket_id"] = [f"TK{i + 1:06d}" for i in range(len(tk))]
    (out_dir / "crm").mkdir(parents=True, exist_ok=True)
    tk.to_csv(out_dir / "crm" / "crm_tickets.csv", index=False)

    # Purchase orders: open POs for fast movers; several overdue (planted), one on the SKU out of stock now
    recent = wms[pd.to_datetime(wms["order_received_at"]) >= pd.Timestamp(as_of) - pd.Timedelta(days=28)]
    velocity = recent.groupby("wms_sku")["qty"].sum().sort_values(ascending=False)
    prods = prods.set_index("wms_sku")
    face_wash = prods[prods["description"].str.contains("Niacinamide Face Wash", case=False)].index[0]
    picks = [s for s in velocity.index[:40] if s != face_wash][:22]
    overdue_skus = set(picks[:5]) | {face_wash}
    pos = []
    for i, sku in enumerate([face_wash] + picks):
        cat = prods.loc[sku, "category"]
        vid, vname = VENDORS[cat]
        lead = LEAD_TIME_DAYS[cat]
        if sku in overdue_skus:
            promised = pd.Timestamp(as_of) - pd.Timedelta(days=int(rng.integers(2, 9)) if sku != face_wash else 5)
        else:
            promised = pd.Timestamp(as_of) + pd.Timedelta(days=int(rng.integers(3, 20)))
        po_date = promised - pd.Timedelta(days=lead)
        qty = int(max(48, round(float(velocity.get(sku, 50)) * 1.5 / 12) * 12))
        pos.append(dict(po_no=f"PO-2611-{i + 1:03d}", vendor_id=vid, vendor_name=vname, po_date=po_date.date().isoformat(),
                        promised_date=promised.date().isoformat(), wms_sku=sku, qty=qty,
                        unit_cost=round(float(rng.uniform(60, 320)), 2), status="open", received_qty=0))
    (out_dir / "purchasing").mkdir(parents=True, exist_ok=True)
    pd.DataFrame(pos).to_csv(out_dir / "purchasing" / "purchase_orders.csv", index=False)

    open_t = tk[tk["status"] == "open"]
    age_h = (now - pd.to_datetime(open_t["created_at"])).dt.total_seconds() / 3600
    over_sla = open_t[open_t["first_response_at"].isna() & (age_h > TICKET_SLA_HOURS)]
    extras = dict(
        tickets=int(len(tk)), open_tickets=int(len(open_t)), tickets_open_over_sla=int(len(over_sla)),
        stuck_orders=int(len(stuck)), stuck_orders_with_wismo_ticket=int(len(stuck_with_ticket)),
        wismo_open_on_stuck=int(((tk["category"] == "where_is_my_order") & (tk["status"] == "open")
                                 & tk["order_ref"].isin(stuck_with_ticket)).sum()),
        out_of_stock_queries=6, purchase_orders=len(pos),
        overdue_pos=sorted(p["po_no"] for p in pos if p["wms_sku"] in overdue_skus),
        overdue_face_wash_po=next(p["po_no"] for p in pos if p["wms_sku"] == face_wash),
        face_wash_wms_sku=face_wash, vendors={v[0]: v[1] for v in VENDORS.values()},
        lead_time_days=LEAD_TIME_DAYS, ticket_sla_hours=TICKET_SLA_HOURS,
    )
    tpath = truth_dir / "ground_truth.json"
    truth = json.loads(tpath.read_text()) if tpath.exists() else {}
    truth["extras"] = extras
    tpath.write_text(json.dumps(truth, indent=1))
    return extras
