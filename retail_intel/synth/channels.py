"""Marketplace and quick-commerce sales, ad spend and fixed costs for the larger demo (about Rs 25 Cr a year).

Indian beauty D2C brands of this size sell on their own website AND on Amazon, Nykaa, Flipkart and quick commerce
(Blinkit / Zepto / Instamart). Those channels send a daily or weekly settlement report, not one row per shopper, so
each channel day is written as one billing line per product with the units, the price after the channel discount,
and the number of orders. Channels ship from their own warehouses: no rows in our warehouse dispatch file, no
customer ids. A product that is out of stock in our warehouse is not sold on the channels that day either (they are
replenished from the same stock).

Also written:
    marketing/ad_spend_daily.csv  date, platform, channel, spend (Meta and Google drive the website; each
                                  marketplace has its own ads; influencers support every channel)
    finance/opex_monthly.csv      month, head, amount (salaries, rent and warehouse, tech, agency, admin)

Own seed: the website data written before this is not changed.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 7373
# channel: (label, invoice prefix, annual sales target ex-GST in Rs, products listed, discounts, units per order,
#           share of units returned)
CHANNELS = {
    "amazon": ("Amazon", "AMZ", 7.0e7, 200, ([.10, .15, .20], [.4, .4, .2]), 1.4, .07),
    "nykaa": ("Nykaa", "NYK", 5.0e7, 150, ([.10, .15, .20], [.3, .5, .2]), 1.35, .05),
    "flipkart": ("Flipkart", "FLK", 2.5e7, 80, ([.15, .20], [.6, .4]), 1.3, .09),
    "quick_commerce": ("Quick commerce", "QCM", 4.5e7, 60, ([0, .05, .10], [.5, .3, .2]), 1.25, .015),
}
LABEL = {k: v[0] for k, v in CHANNELS.items()} | {"website": "Website"}
# platform: (channel it drives, annual spend in Rs). Website ads are set from the website's own sales (WEBSITE_ADS).
WEBSITE_ADS = {"Meta ads": .195, "Google ads": .085}          # share of website net sales (return on ad spend ~3.6x)
AD_PLATFORMS = {
    "Meta ads": ("website", 1.05e7), "Google ads": ("website", 0.45e7), "Amazon ads": ("amazon", 0.85e7),
    "Nykaa ads": ("nykaa", 0.40e7), "Flipkart ads": ("flipkart", 0.22e7), "Quick commerce ads": ("quick_commerce", 0.30e7),
    "Influencers": ("all", 0.25e7),
}
FLIPKART_ADS_UP = (date(2026, 9, 1), 2.4)    # PLANTED: Flipkart ads scaled up 2.4x from September, sales did not follow
OPEX_MONTHLY = {"Salaries": 1_500_000, "Rent and warehouse": 350_000, "Tech and software": 150_000,
                "Agency and content": 250_000, "Admin and other": 250_000}
FESTIVE = [(date(2026, 11, 1), date(2026, 11, 10), 2.2), (date(2025, 11, 24), date(2025, 11, 30), 1.5),
           (date(2026, 7, 10), date(2026, 7, 14), 1.8)]      # Diwali, end of season, Amazon Prime Day-style event
DOW = [1.0, .95, .95, 1.0, 1.05, 1.15, 1.2]


def _season(d: date, start: date) -> float:
    m = (d.year - start.year) * 12 + d.month - start.month
    f = DOW[d.weekday()] * (1 + 0.02 * m)                    # channels grow a little faster than the website
    for a, b, x in FESTIVE:
        if a <= d <= b:
            f *= x
    return f


def _out_of_stock(src: Path) -> set[tuple[str, str]]:
    s = pd.read_csv(src / "wms/wms_stock_snapshots.csv", dtype=str, usecols=["snapshot_date", "wms_sku", "qty_on_hand"])
    s["q"] = pd.to_numeric(s["qty_on_hand"], errors="coerce").clip(lower=0)
    t = s.groupby(["wms_sku", "snapshot_date"])["q"].sum()
    return set(t[t <= 0].index)


def channel_rows(prods: pd.DataFrame, days: list[date], start: date, oos: set, rng: np.random.Generator,
                 web_rank: list[str], scale: float = 1.0) -> tuple[list[dict], list[dict]]:
    """Billing lines and refunds for every channel on the given days."""
    bill, refunds = [], []
    nd_year = 365
    season = np.array([_season(d, start) for d in days])
    year_norm = np.mean([_season(start + timedelta(i), start) for i in range(nd_year)])
    by_bc = prods.set_index("barcode")
    rno = 0
    for ch, (label, pre, target, n_list, (disc, dp), upo, ret) in CHANNELS.items():
        listed = web_rank[:n_list]
        listed = list(rng.permutation(listed[:10])) + listed[10:]          # each channel's best sellers differ a little
        w = np.arange(1, len(listed) + 1, dtype=float) ** -0.85
        w /= w.sum()
        mrp = by_bc.loc[listed, "mrp"].astype(float).to_numpy()
        avg_price = float((w * mrp).sum()) * (1 - float(np.dot(disc, dp))) / 1.0
        units_per_day = target * scale / avg_price / nd_year
        for di, d in enumerate(days):
            lam = units_per_day * season[di] / year_norm * w
            units = rng.poisson(lam)
            for k in np.nonzero(units)[0]:
                bc = listed[k]
                p = by_bc.loc[bc]
                if (p["wms_sku"], d.isoformat()) in oos:
                    continue
                q = int(units[k])
                dpct = float(rng.choice(disc, p=dp))
                if any(a <= d <= b for a, b, _ in FESTIVE):
                    dpct = min(dpct + .05, .25)
                gross = q * float(p["mrp"])
                da = round(gross * dpct, 2)
                tv = round(gross - da, 2)
                tax = round(tv * .18, 2)
                ref = f"{pre}-{d:%Y%m%d}-{bc}"
                bill.append(dict(invoice_no=ref, order_ref=ref, line_no=1, invoice_ts=f"{d.isoformat()} 23:00:00",
                                 customer_id="", sku_code=p["sku_code"], barcode=bc,
                                 item_description=p["item_description"], qty=q, mrp=float(p["mrp"]),
                                 discount_amt=da, taxable_value=tv, tax_rate=18, tax_amt=tax,
                                 total_amt=round(tv + tax, 2), status="paid", payment_mode="Channel settlement",
                                 channel=ch, orders=max(1, int(round(q / upo)))))
                r = int(rng.binomial(q, ret))
                if r:
                    rd = d + timedelta(days=int(rng.integers(7, 15)))
                    rno += 1
                    refunds.append(dict(refund_id=f"RF-{pre}-{rno:06d}", order_ref=ref, sku_code=p["sku_code"], qty=r,
                                        refund_amt=round((tv + tax) * r / q, 2), reason=p["reason_pick"](rng),
                                        refund_date=rd.isoformat()))
    return bill, refunds


def _products(src: Path) -> tuple[pd.DataFrame, list[str]]:
    from .generate import RETURN_REASONS
    wp = pd.read_csv(src / "wms/wms_products.csv", dtype=str)
    b = pd.read_csv(src / "billing/billing_invoices.csv", dtype=str, keep_default_na=False)
    if "channel" in b.columns:
        b = b[b["channel"].isin(["", "website"])]
    paid = b[b["status"] == "paid"]
    price = paid.drop_duplicates("barcode", keep="last").set_index("barcode")[["sku_code", "item_description", "mrp"]]
    rank = paid.assign(q=paid["qty"].astype(int)).groupby("barcode")["q"].sum().sort_values(ascending=False)
    prods = wp.merge(price, left_on="barcode", right_index=True, how="inner")

    def picker(cat):
        reasons, pr = RETURN_REASONS[cat]
        return lambda rng: str(rng.choice(reasons, p=pr))
    prods["reason_pick"] = prods["category"].map(picker)
    return prods, [bc for bc in rank.index if bc in set(prods["barcode"])]


def ad_spend_rows(days: list[date], start: date, rng: np.random.Generator, website_sales: float | None = None) -> list[dict]:
    norm = np.mean([_season(start + timedelta(i), start) for i in range(365)])
    plats = dict(AD_PLATFORMS)
    if website_sales:
        plats |= {p: ("website", website_sales * s) for p, s in WEBSITE_ADS.items()}
    out = []
    for d in days:
        f = _season(d, start) / norm
        for plat, (ch, yearly) in plats.items():
            up = FLIPKART_ADS_UP[1] if ch == "flipkart" and d >= FLIPKART_ADS_UP[0] else 1.0
            out.append(dict(date=d.isoformat(), platform=plat, channel=ch,
                            spend=round(yearly / 365 * f * up * rng.uniform(.85, 1.15), 2)))
    return out


def generate_channels(out_dir: str | Path, truth_dir: str | Path, start: date, end: date) -> dict:
    src, truth = Path(out_dir), Path(truth_dir)
    rng = np.random.default_rng(SEED)
    prods, rank = _products(src)
    days = [start + timedelta(i) for i in range((end - start).days + 1)]
    bill, refunds = channel_rows(prods, days, start, _out_of_stock(src), rng, rank)
    refunds = [x for x in refunds if x["refund_date"] <= end.isoformat()]
    b = pd.read_csv(src / "billing/billing_invoices.csv", dtype=str, keep_default_na=False)
    b["channel"], b["orders"] = "website", "1"
    pd.concat([b, pd.DataFrame(bill).astype(str)], ignore_index=True).to_csv(src / "billing/billing_invoices.csv", index=False)
    r = pd.read_csv(src / "billing/billing_refunds.csv", dtype=str, keep_default_na=False)
    pd.concat([r, pd.DataFrame(refunds).astype(str)], ignore_index=True).to_csv(src / "billing/billing_refunds.csv", index=False)
    (src / "marketing").mkdir(exist_ok=True)
    paid = b[b["status"] == "paid"]
    site_sales = float(pd.to_numeric(paid["taxable_value"], errors="coerce").sum()) * 365 / len(days)
    ads = pd.DataFrame(ad_spend_rows(days, start, rng, site_sales))
    ads.to_csv(src / "marketing/ad_spend_daily.csv", index=False)
    months = sorted({d.strftime("%Y-%m") for d in days})
    opex = [dict(month=m, head=h, amount=round(a * (1 + 0.01 * i) * (1.0 if h != "Admin and other" else rng.uniform(.8, 1.2))))
            for i, m in enumerate(months) for h, a in OPEX_MONTHLY.items()]
    (src / "finance").mkdir(exist_ok=True)
    pd.DataFrame(opex).to_csv(src / "finance/opex_monthly.csv", index=False)
    # open purchase orders were sized on website sales alone; the warehouse also restocks the marketplaces, so scale
    # each open PO to the product's sales on every channel (about six weeks of demand, as before)
    pp = src / "purchasing/purchase_orders.csv"
    if pp.exists() and bill:
        pos = pd.read_csv(pp, dtype=str, keep_default_na=False)
        bd0 = pd.DataFrame(bill)
        recent = (end - timedelta(days=27)).isoformat()
        site = b[(b["status"] == "paid") & (b["invoice_ts"].str[:10] >= recent)]
        site_u = site.assign(q=site["qty"].astype(float)).groupby("barcode")["q"].sum()
        ch_u = bd0[bd0["invoice_ts"].str[:10] >= recent].groupby("barcode")["qty"].sum()
        bc_of = dict(zip(prods["wms_sku"], prods["barcode"]))
        def scaled(r):
            bc = bc_of.get(r["wms_sku"])
            w = float(site_u.get(bc, 0))
            f = (w + float(ch_u.get(bc, 0))) / w if w else 1.0
            return str(int(max(48, round(float(r["qty"]) * f / 12) * 12))) if r["status"] == "open" else r["qty"]
        pos["qty"] = pos.apply(scaled, axis=1)
        pos.to_csv(pp, index=False)
    bd = pd.DataFrame(bill)
    out = dict(channels={c: round(float(bd.loc[bd["channel"] == c, "taxable_value"].sum()), 2) for c in CHANNELS},
               channel_lines=len(bd), ad_spend=round(float(ads["spend"].sum()), 2),
               opex=round(float(sum(o["amount"] for o in opex)), 2))
    tj = truth / "ground_truth.json"
    t = json.loads(tj.read_text()) if tj.exists() else {}
    t["channels"] = out
    tj.write_text(json.dumps(t, indent=1))
    return out


FLIPKART_LATE_DAYS = 2


def extend_refunds(src: Path, days: list[date], seed: int = 2913) -> int:
    """Refunds that land on the new days, for sales 7-14 days earlier (website and channels), at the usual rates."""
    rng = np.random.default_rng(seed)
    b = pd.read_csv(src / "billing/billing_invoices.csv", dtype=str, keep_default_na=False)
    r = pd.read_csv(src / "billing/billing_refunds.csv", dtype=str, keep_default_na=False)
    if "channel" not in b.columns:
        b["channel"] = "website"
    b["channel"] = b["channel"].replace("", "website")
    b["d"] = b["invoice_ts"].str[:10]
    paid = b[b["status"] == "paid"]
    done = set(zip(r["order_ref"], r["sku_code"]))
    first_new = days[0].isoformat()
    site = paid[paid["channel"] == "website"]
    past = site[(site["d"] < first_new) & (site["d"] >= (days[0] - timedelta(days=90)).isoformat())]
    refunded = sum(1 for k in zip(past["order_ref"], past["sku_code"]) if k in done)
    p_site = refunded / max(len(past), 1) / 7                     # each line can be refunded on one of 7 days
    reasons = r["reason"].tolist() or ["other"]
    ret = {k: v[6] for k, v in CHANNELS.items()}
    out, n = [], 0
    for d in days:
        lo, hi = (d - timedelta(days=14)).isoformat(), (d - timedelta(days=7)).isoformat()
        cand = paid[(paid["d"] >= lo) & (paid["d"] <= hi)]
        for x in cand.itertuples():
            if (x.order_ref, x.sku_code) in done:
                continue
            q = int(float(x.qty))
            if x.channel == "website":
                k = q if rng.random() < p_site else 0
            else:
                k = int(rng.binomial(q, ret.get(x.channel, .05) / 7))
            if not k:
                continue
            n += 1
            done.add((x.order_ref, x.sku_code))
            out.append(dict(refund_id=f"RF-X-{d:%m%d}-{n:05d}", order_ref=x.order_ref, sku_code=x.sku_code, qty=k,
                            refund_amt=round(float(x.total_amt) * k / q, 2), reason=reasons[int(rng.integers(len(reasons)))],
                            refund_date=d.isoformat()))
    if out:
        pd.concat([r, pd.DataFrame(out).astype(str)], ignore_index=True).to_csv(src / "billing/billing_refunds.csv", index=False)
    return len(out)


def extend_channels(src: Path, days: list[date], seed: int = 2912) -> int:
    """New channel days for the extension: same model, own seed. Ad spend copies the same weekday a week before."""
    b = pd.read_csv(src / "billing/billing_invoices.csv", dtype=str, keep_default_na=False)
    if "channel" not in b.columns or not (b["channel"] != "website").any():
        return 0
    rng = np.random.default_rng(seed)
    prods, rank = _products(src)
    first = date.fromisoformat(b["invoice_ts"].str[:10].min())
    bill, _ = channel_rows(prods, days, first, _out_of_stock(src), rng, rank)
    # PLANTED: the Flipkart settlement report arrives two days late, so its last two days are not in the data yet
    cut = (days[-1] - timedelta(days=FLIPKART_LATE_DAYS)).isoformat()
    bill = [x for x in bill if not (x["channel"] == "flipkart" and x["invoice_ts"][:10] > cut)]
    pd.concat([b, pd.DataFrame(bill).astype(str)], ignore_index=True).to_csv(src / "billing/billing_invoices.csv", index=False)
    ap = src / "marketing/ad_spend_daily.csv"
    if ap.exists():
        a = pd.read_csv(ap, dtype=str, keep_default_na=False)
        new = [{**x, "date": d.isoformat()} for d in days
               for x in a[a["date"] == (d - timedelta(days=7)).isoformat()].to_dict("records")]
        pd.concat([a, pd.DataFrame(new)], ignore_index=True).to_csv(ap, index=False)
    return len(bill)
