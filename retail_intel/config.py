"""Central settings. Change numbers here, not inside the code."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SOURCE_DIR = DATA_DIR / "source"      # the three "client systems" (CSV exports)
TRUTH_DIR = DATA_DIR / "truth"        # what the generator planted (used by tests only)
DB_PATH = Path(os.environ.get("RI_DB_PATH") or DATA_DIR / "glowbasket.db")   # RI_DB_PATH: tests point the app at a copy
OVERRIDES_PATH = DATA_DIR / "sku_map_overrides.csv"   # human-approved SKU mappings

# Default business rules. They live in the business_context table so the
# owner can change them without touching code.
DEFAULT_CONTEXT = {
    "gross_margin_target_pct": 30.0,   # gross margin (after product cost, discounts, refunds) the owner wants to protect
    "slow_mover_days_of_supply": 120, # above this a SKU is "slow"
    "low_stock_days_of_supply": 7,    # below this a SKU needs a reorder now
    "expiry_horizon_days": 90,        # batches expiring within this window are watched
    "dispatch_sla_hours": 48,         # order-to-dispatch promise
    "stuck_after_days": 4,            # a paid order not dispatched after this many days counts as stuck
    "ticket_first_response_sla_hours": 24,
    "deep_discount_pct": 25,
    "monthly_margin_target_pct": 55,  # blended gross margin the month should land at (the 30% rule is per sale)          # discounts at or above this must be covered by an approved offer   # a customer ticket must get a first reply within this many hours
    "markdown_elasticity": 1.5,       # ASSUMPTION: +1.5% units per +1% discount (untested)
    "lookback_days": 28,              # window used for run-rates
}


@dataclass(frozen=True)
class SynthConfig:
    """Size and dates of the pretend business, GlowBasket."""
    seed: int = 42
    n_skus: int = 200
    target_orders: int = 30000
    start: date = date(2025, 11, 24)
    end: date = date(2026, 11, 23)
    channels: bool = False        # True: add Amazon, Nykaa, Flipkart, quick commerce, ad spend and fixed costs
    realistic_customers: bool = False   # True: returning customers are mostly recent and frequent buyers
    views_per_line: float = 35.0  # website product views per ordered line (GA4 item views)


# The demo the app shows: a brand of about Rs 25 Cr a year across its website and four channels. The tests use the
# smaller default (website only), which is quicker to build and is what the planted numbers in the tests refer to.
DEMO_SCALE = SynthConfig(n_skus=400, target_orders=85000, channels=True, realistic_customers=True, views_per_line=60.0)
