"""Extend the demo by a few days of trading (24-29 Nov 2026) on top of the existing data, without regenerating it, so
everything planted and tested up to 23 Nov stays exactly as it was. Used to show how the agents treat issues over time:
old ones that shrink or clear, new ones, and the same kind of problem growing again.

Each new day copies the same weekday of the week before (orders, web traffic, tickets) as a template, draws stock
batch by batch (first expiry first), and skips what is out of stock. Planted changes (written to truth/extension.json):
    stuck orders    30 of the 73 orders stuck at 23 Nov are dispatched on 25 Nov; the normal queue of the last days
                    is dispatched on 24 Nov; 15 NEW orders get stuck (24-27 Nov)
    unbilled        20 of the 48 shipments without an invoice are billed on 26 Nov
    purchase orders the face wash PO (PO-2611-001) lands 27 Nov, PO-2611-002 and PO-2611-015 land 26 Nov; the POs
                    promised 26-28 Nov that are not received become late
    new stockout    the fast seller with the least cover runs out
    complaints      new tickets every day, plus 'where is my order' tickets on the newly stuck orders
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

THROUGH = date(2026, 11, 29)
SEED = 2911
RECEIVE = {"PO-2611-002": date(2026, 11, 26), "PO-2611-015": date(2026, 11, 26), "PO-2611-001": date(2026, 11, 27)}
DISPATCH_OLD_STUCK = 30
NEW_STUCK = 15
BILL_UNBILLED = 20
STUCK_AFTER_DAYS = 4             # the business rule: paid and not dispatched for this many days = stuck


def _read(src: Path, rel: str, **kw) -> pd.DataFrame:
    return pd.read_csv(src / rel, dtype=str, keep_default_na=False, **kw)


def _write(df: pd.DataFrame, src: Path, rel: str) -> None:
    df.to_csv(src / rel, index=False)


def last_day(src: str | Path) -> date:
    s = pd.read_csv(Path(src) / "wms/wms_stock_snapshots.csv", usecols=["snapshot_date"])
    return date.fromisoformat(s["snapshot_date"].max())


def extend(src_dir: str | Path, truth_dir: str | Path, through: date = THROUGH, seed: int = SEED) -> dict:
    """Append days up to `through`. Does nothing if the data already reaches that day."""
    src, truth = Path(src_dir), Path(truth_dir)
    start = last_day(src) + timedelta(days=1)
    if start > through:
        return {"added_days": 0}
    rng = np.random.default_rng(seed)
    days = [start + timedelta(d) for d in range((through - start).days + 1)]

    bill_all = _read(src, "billing/billing_invoices.csv")
    site = bill_all["channel"].isin(["", "website"]) if "channel" in bill_all.columns else pd.Series(True, bill_all.index)
    bill, bill_ch = bill_all[site], bill_all[~site]          # channel settlement lines are extended separately
    disp = _read(src, "wms/wms_dispatch.csv")
    snaps = _read(src, "wms/wms_stock_snapshots.csv")
    rec = _read(src, "wms/wms_receipts.csv")
    prods = _read(src, "wms/wms_products.csv")
    webp = _read(src, "website/web_purchases.csv")
    webd = _read(src, "website/web_daily_items.csv")
    sess = _read(src, "website/web_sessions.csv")
    tix = _read(src, "crm/crm_tickets.csv")
    pos = _read(src, "purchasing/purchase_orders.csv")

    bc_to_wms = dict(zip(prods["barcode"], prods["wms_sku"]))
    web_ids = _read(src, "website/web_items.csv")["item_id"]
    num_to_web = {int(i[-3:]): i for i in web_ids}
    wms_to_web = {w: num_to_web.get(int(w[1:]) - 100000) for w in prods["wms_sku"]}

    # ---- stock at the end of the last day, per batch ------------------------------------------------------------
    L = (start - timedelta(days=1)).isoformat()
    st = snaps[(snaps["snapshot_date"] == L) & (snaps["batch_no"] != "NA")].copy()
    st["qty"] = st["qty_on_hand"].astype(int)
    stock = {(r.wms_sku, r.batch_no): [r.qty, r.expiry_date] for r in st.itertuples()}
    all_skus = list(prods["wms_sku"])

    # ---- 1. the old stuck orders: 30 get dispatched on 25 Nov ------------------------------------------------------
    paid = set(bill.loc[bill["status"] == "paid", "order_ref"].str.upper())
    pend = disp[disp["status"] == "PENDING"].copy()
    pend["recv"] = pd.to_datetime(pend["order_received_at"])
    cutoff = pd.Timestamp(L) - pd.Timedelta(days=STUCK_AFTER_DAYS - 1)
    old_stuck = (pend[pend["order_ref"].str.upper().isin(paid) & (pend["recv"] < cutoff)]
                 .sort_values("recv")["order_ref"].unique())
    freed = list(rng.choice(old_stuck, size=min(DISPATCH_OLD_STUCK, len(old_stuck)), replace=False))
    m = disp["order_ref"].isin(freed) & (disp["status"] == "PENDING")
    disp.loc[m, "status"] = "DISPATCHED"
    disp.loc[m, "dispatched_at"] = "2026-11-25 11:20:00"
    # the normal queue: orders of the last few days were waiting for the next dispatch run, not stuck
    queue = disp["status"].eq("PENDING") & (pd.to_datetime(disp["order_received_at"]) >= cutoff)
    disp.loc[queue, "status"] = "DISPATCHED"
    disp.loc[queue, "dispatched_at"] = "2026-11-24 10:30:00"

    # ---- 2. 20 of the shipments without an invoice get billed on 26 Nov --------------------------------------------
    from ..reconcile.sku_mapping import norm_ref            # match order numbers exactly as the pipeline does
    billed_refs = set(norm_ref(bill["order_ref"]))
    unbilled = disp[(disp["status"] != "PENDING") & ~norm_ref(disp["order_ref"]).isin(billed_refs)]
    unb_orders = sorted(unbilled["order_ref"].unique())
    to_bill = list(rng.choice(unb_orders, size=min(BILL_UNBILLED, len(unb_orders)), replace=False)) if unb_orders else []
    price = (bill[bill["status"] == "paid"].drop_duplicates("barcode", keep="last")
             .set_index("barcode")[["sku_code", "item_description", "mrp", "tax_rate"]])
    wms_to_bc = dict(zip(prods["wms_sku"], prods["barcode"]))
    inv_no = int(bill["invoice_no"].str[-6:].astype(int).max())
    new_bill = []
    for ref in to_bill:
        for n, r in enumerate(unbilled[unbilled["order_ref"] == ref].itertuples(), 1):
            bc = wms_to_bc.get(r.wms_sku)
            if bc not in price.index:
                continue
            p = price.loc[bc]
            inv_no += 1
            q, mrp, tr = int(r.qty), float(p["mrp"]), float(p["tax_rate"])
            tv = round(q * mrp, 2)
            new_bill.append(dict(invoice_no=f"INV-2026-{inv_no:06d}", order_ref=ref, line_no=str(n),
                                 invoice_ts="2026-11-26 16:05:00", customer_id="C099999", sku_code=p["sku_code"],
                                 barcode=bc, item_description=p["item_description"], qty=str(q), mrp=str(mrp),
                                 discount_amt="0.0", taxable_value=str(tv), tax_rate=str(int(tr)),
                                 tax_amt=str(round(tv * tr / 100, 2)), total_amt=str(round(tv * (1 + tr / 100), 2)),
                                 status="paid", payment_mode="Prepaid", **({"channel": "website", "orders": "1"}
                                                                           if "channel" in bill.columns else {})))

    # ---- receipts: the POs that land ---------------------------------------------------------------------------------
    arrivals: dict[date, list] = {}
    for _, p in pos.iterrows():
        if p["po_no"] in RECEIVE:
            arrivals.setdefault(RECEIVE[p["po_no"]], []).append(p)
    new_rec = []

    # ---- 3. the fast seller with the least cover runs out: no more stock will arrive for it ----------------------------
    recent = bill[(bill["invoice_ts"].str[:10] > (start - timedelta(days=15)).isoformat()) & (bill["status"] == "paid")]
    sold = recent.assign(w=recent["barcode"].map(bc_to_wms), q=recent["qty"].astype(int)).groupby("w")["q"].sum() / 14
    on = pd.Series({s: sum(v[0] for (k, _), v in stock.items() if k == s) for s in all_skus})
    cover = (on / sold.reindex(on.index)).replace([np.inf], np.nan)
    on_po = set(pos["wms_sku"])
    fast = sold.reindex(cover.index).fillna(0) >= sold.quantile(0.85)          # top sellers
    cand = cover[fast & (cover > 0) & ~cover.index.isin(on_po)].sort_values()
    run_out = cand.index[0] if len(cand) else None

    # ---- new days -----------------------------------------------------------------------------------------------------
    ref_no = int(bill["order_ref"].str.upper().str[2:].astype(int).max())
    new_disp, new_webp, new_snap, stuck_new = [], [], [], []
    stuck_days = [d for d in days if d <= date(2026, 11, 27)]
    stuck_quota = {d: NEW_STUCK // len(stuck_days) + (1 if i < NEW_STUCK % len(stuck_days) else 0)
                   for i, d in enumerate(stuck_days)}
    for d in days:
        for p in arrivals.get(d, []):                                 # stock lands in the morning
            bno = f"B{d.strftime('%y%m%d')}{p['wms_sku'][-3:]}"
            exp = (d + timedelta(days=540)).isoformat()
            stock[(p["wms_sku"], bno)] = [int(p["qty"]), exp]
            new_rec.append(dict(receipt_date=d.isoformat(), wms_sku=p["wms_sku"], batch_no=bno, expiry_date=exp,
                                qty=p["qty"], unit_cost=p["unit_cost"]))
            pos.loc[pos["po_no"] == p["po_no"], ["status", "received_qty"]] = ["received", p["qty"]]
        tmpl_day = (d - timedelta(days=7)).isoformat()
        tmpl = bill[bill["invoice_ts"].str[:10] == tmpl_day]
        for _, o in tmpl.groupby("order_ref", sort=False):
            ref_no += 1
            ref = f"GB{ref_no}"
            ts = d.isoformat() + o.iloc[0]["invoice_ts"][10:]
            cancelled = o.iloc[0]["status"] == "cancelled"
            lines = []
            for _, ln in o.iterrows():
                w = bc_to_wms.get(ln["barcode"])
                q = int(ln["qty"])
                if w is None or (w == run_out and d >= date(2026, 11, 26)):
                    continue
                takes, need = [], q
                for key in sorted([k for k in stock if k[0] == w and stock[k][0] > 0], key=lambda k: stock[k][1]):
                    t = min(need, stock[key][0])
                    takes.append((key, t)); need -= t
                    if need == 0:
                        break
                if need > 0:                                          # not enough stock: the sale is lost
                    continue
                lines.append((ln, w, takes))
            if not lines:
                continue
            stuck = (not cancelled and d in stuck_quota and stuck_quota[d] > 0 and o.iloc[0]["payment_mode"] != "COD")
            if stuck:
                stuck_quota[d] -= 1
                stuck_new.append(ref)
            for n, (ln, w, takes) in enumerate(lines, 1):
                inv_no += 1
                new_bill.append({**ln.to_dict(), "invoice_no": f"INV-2026-{inv_no:06d}", "order_ref": ref,
                                 "line_no": str(n), "invoice_ts": ts})
                if cancelled:
                    continue
                for key, t in takes:
                    stock[key][0] -= t
                    disp_at = "" if stuck else (datetime.fromisoformat(ts) + timedelta(hours=int(rng.integers(14, 30)))
                                                ).isoformat(sep=" ")
                    new_disp.append(dict(order_ref=ref, wms_sku=w, batch_no=key[1], qty=str(t), order_received_at=ts,
                                         dispatched_at=disp_at, status="PENDING" if stuck else "DISPATCHED"))
                if wms_to_web.get(w):
                    new_webp.append(dict(transaction_id=ref, date=d.isoformat(), item_id=wms_to_web[w], quantity=ln["qty"]))
        if run_out and d == date(2026, 11, 26):                       # the last units go (damaged / sold offline)
            for key in [k for k in stock if k[0] == run_out]:
                stock[key][0] = 0
        for s in all_skus:                                            # end-of-day snapshot
            have = [(k, v) for k, v in stock.items() if k[0] == s and v[0] > 0]
            if have:
                new_snap += [dict(snapshot_date=d.isoformat(), wms_sku=s, batch_no=k[1], expiry_date=v[1],
                                  qty_on_hand=str(v[0])) for k, v in have]
            else:
                new_snap.append(dict(snapshot_date=d.isoformat(), wms_sku=s, batch_no="NA", expiry_date="", qty_on_hand="0"))

    # ---- web traffic and tickets: copy the same weekday of the week before ------------------------------------------
    new_webd, new_sess, new_tix = [], [], []
    tno = int(tix["ticket_id"].str[2:].astype(int).max())
    for d in days:
        t = (d - timedelta(days=7)).isoformat()
        new_webd += [{**r, "date": d.isoformat()} for r in webd[webd["date"] == t].to_dict("records")]
        new_sess += [{**r, "date": d.isoformat()} for r in sess[sess["date"] == t].to_dict("records")]
        for r in tix[tix["created_at"].str[:10] == t].to_dict("records"):
            tno += 1
            open_ = d >= date(2026, 11, 28)
            new_tix.append({**r, "ticket_id": f"TK{tno:06d}", "created_at": d.isoformat() + r["created_at"][10:],
                            "status": "open" if open_ else "closed",
                            "first_response_at": "" if open_ else d.isoformat() + " 18:00:00",
                            "closed_at": "" if open_ else (d + timedelta(days=1)).isoformat() + " 12:00:00"})
    for ref in stuck_new[:6]:                                          # customers chase the newly stuck orders
        tno += 1
        new_tix.append(dict(ticket_id=f"TK{tno:06d}", created_at="2026-11-28 10:15:00", channel="whatsapp",
                            customer_id="C099998", order_ref=ref, category="where_is_my_order", priority="high",
                            status="open", first_response_at="", closed_at="", subject=f"Where is my order {ref}?"))

    # ---- write ---------------------------------------------------------------------------------------------------------
    _write(pd.concat([bill, pd.DataFrame(new_bill), bill_ch], ignore_index=True), src, "billing/billing_invoices.csv")
    _write(pd.concat([disp, pd.DataFrame(new_disp)], ignore_index=True), src, "wms/wms_dispatch.csv")
    _write(pd.concat([snaps, pd.DataFrame(new_snap)], ignore_index=True), src, "wms/wms_stock_snapshots.csv")
    _write(pd.concat([rec, pd.DataFrame(new_rec)], ignore_index=True), src, "wms/wms_receipts.csv")
    _write(pd.concat([webp, pd.DataFrame(new_webp)], ignore_index=True), src, "website/web_purchases.csv")
    _write(pd.concat([webd, pd.DataFrame(new_webd)], ignore_index=True), src, "website/web_daily_items.csv")
    _write(pd.concat([sess, pd.DataFrame(new_sess)], ignore_index=True), src, "website/web_sessions.csv")
    _write(pd.concat([tix, pd.DataFrame(new_tix)], ignore_index=True), src, "crm/crm_tickets.csv")
    _write(pos, src, "purchasing/purchase_orders.csv")
    from .channels import extend_channels, extend_refunds   # marketplaces and quick commerce, when the data has them
    ch_lines = extend_channels(src, days)
    refunds_added = extend_refunds(src, days)               # refunds keep arriving on the new days
    out = dict(added_days=len(days), channel_lines=ch_lines, refunds_added=refunds_added, first=days[0].isoformat(), last=days[-1].isoformat(),
               old_stuck_dispatched=sorted(freed), new_stuck=stuck_new, billed_unbilled=sorted(to_bill),
               received=sorted(RECEIVE), new_stockout_wms=run_out,
               new_stockout_barcode=wms_to_bc.get(run_out), new_orders=ref_no)
    truth.mkdir(parents=True, exist_ok=True)
    (truth / "extension.json").write_text(json.dumps(out, indent=1, default=str))
    return out
