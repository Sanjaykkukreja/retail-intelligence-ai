"""Synthetic approved-offers register and prior-year daily sales by category, built from the generated billing and
warehouse files. Own seed: nothing in the existing data changes.

Planted on purpose (ground_truth.json -> "commercial"):
  - approved offers: end-of-season sale up to 20%, Diwali sale up to 25% sitewide, a 35% CLEARANCE on 4 of the 12
    "leaky" SKUs, and near-expiry markdowns. The other 8 leaky SKUs were sold at 35% with only the 25% sitewide
    approval: "deeper than approved".
  - prior year (the 364 days before the first order): this year's normal days divided by a planted growth rate per
    category (Makeup is DECLINING), with last year's Diwali on last year's dates. A summary like this is how clients
    usually supply older years.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

SEED = 5151
GROWTH = {"Skincare": 0.24, "Haircare": 0.11, "Makeup": -0.09, "Bath & Body": 0.16, "Fragrance": 0.38}
LY_MARGIN = {"Skincare": 57.5, "Haircare": 58.0, "Makeup": 57.0, "Bath & Body": 53.0, "Fragrance": 51.0}
EVENTS = [  # name, start, end, kind (also written to the client calendar in catalog/clients/demo.toml)
    ("End of season sale 2024", date(2024, 11, 25), date(2024, 12, 1), "sale"),
    ("Diwali 2025", date(2025, 10, 17), date(2025, 10, 26), "festive"),
    ("End of season sale 2025", date(2025, 11, 24), date(2025, 11, 30), "sale"),
    ("Diwali sale 2026", date(2026, 11, 1), date(2026, 11, 10), "festive"),
]
CY_DISRUPTIONS = [(date(2026, 10, 12), date(2026, 10, 20)), (date(2026, 9, 14), date(2026, 9, 20)),
                  (date(2026, 8, 3), date(2026, 8, 9))]      # stockout, dispatch delay, checkout failure (this year only)


def generate_commercial(out_dir: str | Path, truth_dir: str | Path) -> dict:
    rng = np.random.default_rng(SEED)
    out_dir, truth_dir = Path(out_dir), Path(truth_dir)
    truth = json.loads((truth_dir / "ground_truth.json").read_text())
    planted = truth["planted"]
    prods = pd.read_csv(out_dir / "wms" / "wms_products.csv", dtype=str)
    name_of = prods.set_index("barcode")["description"].to_dict()

    # ---------------------------------------------------------------- approved offers register
    leaky = sorted(planted["leaky_barcodes"])
    approved_leaky = leaky[:4]
    offers = [dict(offer_id="OF-001", name="End of season sale", scope="sitewide", scope_value="", max_discount_pct=20,
                   start="2025-11-24", end="2025-11-30", reason="season_sale"),
              dict(offer_id="OF-002", name="Diwali sale", scope="sitewide", scope_value="", max_discount_pct=25,
                   start="2026-11-01", end="2026-11-10", reason="festive")]
    for i, b in enumerate(approved_leaky):
        offers.append(dict(offer_id=f"OF-{3 + i:03d}", name=f"Clearance: {name_of.get(b, b)}", scope="sku", scope_value=b,
                           max_discount_pct=35, start="2026-11-01", end="2026-11-10", reason="clearance"))
    for j, b in enumerate(sorted(planted["near_expiry_plant_barcodes"])):
        offers.append(dict(offer_id=f"OF-{7 + j:03d}", name=f"Near-expiry markdown: {name_of.get(b, b)}", scope="sku",
                           scope_value=b, max_discount_pct=30, start="2026-11-15", end="2026-12-31", reason="near_expiry"))
    of = pd.DataFrame(offers).assign(approved_by="Owner", approved_on=lambda d: d["start"])
    (out_dir / "marketing").mkdir(parents=True, exist_ok=True)
    of.to_csv(out_dir / "marketing" / "approved_offers.csv", index=False)

    # ---------------------------------------------------------------- prior-year daily summary by category
    bill = pd.read_csv(out_dir / "billing" / "billing_invoices.csv", dtype={"barcode": str, "customer_id": str},
                       low_memory=False)
    bill = bill[bill["status"] == "paid"].drop_duplicates(["invoice_no", "line_no"])
    cat = prods.set_index("barcode")["category"]
    bill["category"] = bill["barcode"].map(cat)
    bill["date"] = pd.to_datetime(bill["invoice_ts"]).dt.date
    daily = bill.groupby(["date", "category"]).agg(sales=("taxable_value", "sum"), units=("qty", "sum")).reset_index()
    days = pd.date_range(min(daily["date"]), max(daily["date"])).date
    grid = pd.MultiIndex.from_product([days, sorted(GROWTH)], names=["date", "category"])
    daily = daily.set_index(["date", "category"]).reindex(grid, fill_value=0).reset_index()
    special = [(s, e) for _, s, e, _ in EVENTS] + CY_DISRUPTIONS

    def is_special(d):
        return any(s <= d <= e for s, e in special)

    rows = []
    for c, g in daily.groupby("category"):
        g = g.sort_values("date").reset_index(drop=True)
        normal = g[~g["date"].map(is_special)]
        base = normal.set_index("date")[["sales", "units"]].rolling(21, center=True, min_periods=5).median()
        base = base.reindex(g["date"]).interpolate(limit_direction="both").to_numpy()
        for i, r in g.iterrows():
            d = r["date"]
            s, u = (base[i] if is_special(d) else (r["sales"], r["units"]))
            ly = d - timedelta(days=364)
            factor = next((1.9 if k == "festive" else 1.5 for _, a, b, k in EVENTS if a <= ly <= b), 1.0)
            noise = rng.uniform(0.93, 1.07)
            sales = float(s) / (1 + GROWTH[c]) * factor * noise
            margin_pct = LY_MARGIN[c] - (8 if factor > 1 else 0) + rng.normal(0, 0.8)
            rows.append(dict(date=ly.isoformat(), category=c, sales_ex_gst=round(sales, 2),
                             gross_margin=round(sales * margin_pct / 100, 2), units=int(round(float(u) / (1 + GROWTH[c]) * factor))))
    (out_dir / "history").mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).sort_values(["date", "category"]).to_csv(out_dir / "history" / "category_daily_history.csv", index=False)

    commercial = dict(approved_leaky=approved_leaky, unapproved_leaky=leaky[4:], offers=len(of),
                      growth=GROWTH, events=[dict(name=n, start=s.isoformat(), end=e.isoformat(), kind=k) for n, s, e, k in EVENTS],
                      history_start=min(r["date"] for r in rows), history_end=max(r["date"] for r in rows))
    truth["commercial"] = commercial
    (truth_dir / "ground_truth.json").write_text(json.dumps(truth, indent=1))
    return commercial
