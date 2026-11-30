"""Data health: is each source fresh, complete and the shape we expect?

A real client's exports arrive late, half-written or with a renamed column. An owner who sees one wrong number stops
trusting all of them, so every refresh checks each feed and says plainly what is missing:

    late       the feed stops 1-2 days before the latest data (common for marketplace settlements)
    stale      3 days or more behind
    thin       its last day has under half the usual rows (a partial file?)
    changed    columns were added or removed since the last load (a renamed column breaks the numbers silently)
    not connected   an optional source is absent; says what it would unlock

Checked after every load (pipeline) and stored in data_health; agents get the warnings with their context, and
Today / Business show a banner while anything is late or stale.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

from .. import db

OK, LATE, STALE, THIN, CHANGED, MISSING = "Up to date", "Late", "Stale", "Thin", "Columns changed", "Not connected"
TONE = {OK: "good", LATE: "warn", THIN: "warn", CHANGED: "warn", STALE: "bad", MISSING: ""}
LATE_DAYS, STALE_DAYS, THIN_SHARE = 1, 3, 0.5


@dataclass(frozen=True)
class Feed:
    label: str
    table: str
    day: str                 # SQL expression giving the row's date (YYYY-MM-DD)
    where: str = ""          # SQL filter (one channel of the billing file)
    cadence: str = "daily"   # daily | monthly | event (receipts, POs: no expected rhythm) | reference
    unlocks: str = ""        # what the source adds, shown when it is not connected
    file: str = ""
    volume: bool = True      # check the last day's row count (off for lumpy feeds such as refunds)


CHANNEL = "coalesce(nullif(channel, ''), 'website')"
FEEDS = [
    Feed("Website sales (billing)", "raw_billing_invoices", "substr(invoice_ts, 1, 10)", f"{CHANNEL} = 'website'",
         file="billing/billing_invoices.csv"),
    Feed("Amazon settlement", "raw_billing_invoices", "substr(invoice_ts, 1, 10)", f"{CHANNEL} = 'amazon'",
         file="billing/billing_invoices.csv"),
    Feed("Nykaa settlement", "raw_billing_invoices", "substr(invoice_ts, 1, 10)", f"{CHANNEL} = 'nykaa'",
         file="billing/billing_invoices.csv"),
    Feed("Flipkart settlement", "raw_billing_invoices", "substr(invoice_ts, 1, 10)", f"{CHANNEL} = 'flipkart'",
         file="billing/billing_invoices.csv"),
    Feed("Quick commerce settlement", "raw_billing_invoices", "substr(invoice_ts, 1, 10)", f"{CHANNEL} = 'quick_commerce'",
         file="billing/billing_invoices.csv"),
    Feed("Refunds", "raw_billing_refunds", "substr(refund_date, 1, 10)", file="billing/billing_refunds.csv", volume=False),
    Feed("Warehouse stock counts", "raw_wms_snapshots", "snapshot_date", file="wms/wms_stock_snapshots.csv"),
    Feed("Warehouse dispatches", "raw_wms_dispatch", "substr(order_received_at, 1, 10)", file="wms/wms_dispatch.csv"),
    Feed("Warehouse receipts", "raw_wms_receipts", "receipt_date", cadence="event", file="wms/wms_receipts.csv"),
    Feed("Website analytics: sessions", "raw_web_sessions", "date", file="website/web_sessions.csv"),
    Feed("Website analytics: product views", "raw_web_daily_items", "date", file="website/web_daily_items.csv"),
    Feed("Website analytics: purchases", "raw_web_purchases", "date", file="website/web_purchases.csv"),
    Feed("Customer tickets", "raw_crm_tickets", "substr(created_at, 1, 10)",
         unlocks="the Customer care agent (reply times, complaints by product)", file="crm/crm_tickets.csv", volume=False),
    Feed("Purchase orders", "raw_purchase_orders", "po_date", cadence="event",
         unlocks="late-vendor checks and stock that is already on order", file="purchasing/purchase_orders.csv"),
    Feed("Ad spend", "raw_ad_spend", "date", unlocks="marketing, CM2 and return on ad spend in the P&L",
         file="marketing/ad_spend_daily.csv"),
    Feed("Fixed costs", "raw_opex", "month", cadence="monthly", unlocks="EBITDA in the P&L", file="finance/opex_monthly.csv"),
    Feed("Approved offers", "raw_approved_offers", "approved_on", cadence="reference",
         unlocks="telling approved discounts from leakage", file="marketing/approved_offers.csv"),
    Feed("Last year's sales by category", "raw_category_history", "date", cadence="reference",
         unlocks="growth against last year", file="history/category_daily_history.csv"),
]


def _columns(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'pragma table_info("{table}")') if not r[1].startswith("_")]


def _column_changes(conn, table: str, cols: list[str]) -> tuple[list[str], list[str]]:
    """Compare with the columns seen at the previous load, then remember these."""
    conn.execute("create table if not exists data_health_columns (tbl text primary key, columns text, seen_at text)")
    r = conn.execute("select columns from data_health_columns where tbl = ?", (table,)).fetchone()
    conn.execute("insert or replace into data_health_columns values (?, ?, ?)",
                 (table, json.dumps(cols), datetime.now().isoformat(timespec="seconds")))
    if not r:
        return [], []
    before = json.loads(r[0])
    return [c for c in cols if c not in before], [c for c in before if c not in cols]


def _where(conn, f: Feed) -> str | None:
    """The feed's filter; None = skip the feed (a channel feed on a billing file that has no channel column)."""
    if "channel" in f.where and "channel" not in _columns(conn, f.table):
        return "" if f.where.endswith("= 'website'") else None
    return f.where


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days


def check(conn, remember_columns: bool = True) -> pd.DataFrame:
    """One row per feed: status, data through, days behind the latest data, rows on its last day vs normal, a note."""
    rows, seen_tables = [], set()
    lasts = {}
    for f in FEEDS:
        if not db.table_exists(conn, f.table) or (fw := _where(conn, f)) is None:
            continue
        w = f"where {fw}" if fw else ""
        lasts[f.label] = conn.execute(f"select max({f.day}) from {f.table} {w}").fetchone()[0]
    daily = [v for f in FEEDS if f.cadence == "daily" and (v := lasts.get(f.label))]
    ref = max(daily) if daily else None
    for f in FEEDS:
        base = dict(feed=f.label, file=f.file, data_through="", days_behind=None, last_day_rows=None, normal_rows=None)
        if not db.table_exists(conn, f.table):
            rows.append(dict(base, status=MISSING, note=f"Unlocks {f.unlocks}." if f.unlocks else "Required."))
            continue
        fw = _where(conn, f)
        if fw is None:
            continue
        w = f"and {fw}" if fw else ""
        last = lasts.get(f.label)
        if last is None:
            if f.where:                                     # the file has no rows for this channel: not sold there
                continue
            rows.append(dict(base, status=STALE, note="The file arrived empty."))
            continue
        status, notes = OK, []
        behind = None
        if f.cadence == "daily" and ref:
            behind = _days(ref, last)
            if behind >= STALE_DAYS:
                status = STALE
            elif behind >= LATE_DAYS:
                status = LATE
            if behind:
                notes.append(f"Stops {behind} day{'s' if behind > 1 else ''} before the rest; totals for "
                             f"{'that day' if behind == 1 else 'those days'} leave it out.")
            per_day = db.read(conn, f"""select {f.day} as d, count(*) as n from {f.table} where {f.day} <= ? {w}
                                        group by 1 order by 1 desc limit 29""", (last,))
            if f.volume and len(per_day) >= 8:
                last_n, normal = int(per_day["n"].iloc[0]), float(per_day["n"].iloc[1:].median())
                base.update(last_day_rows=last_n, normal_rows=round(normal))
                if normal and last_n < THIN_SHARE * normal and status == OK:
                    status = THIN
                    notes.append(f"Its last day has {100 * last_n / normal:.0f}% of the usual rows: the file may be partial.")
        elif f.cadence == "monthly" and ref:
            want = (date.fromisoformat(ref).replace(day=1) - pd.DateOffset(months=1)).strftime("%Y-%m")
            if last[:7] < want:
                status = LATE
                notes.append(f"Last month in the file is {last[:7]}; {want} is missing, so EBITDA for it is overstated.")
        if f.table not in seen_tables:
            seen_tables.add(f.table)
            if remember_columns:
                added, removed = _column_changes(conn, f.table, _columns(conn, f.table))
                if added or removed:
                    if status == OK:
                        status = CHANGED
                    notes.append("Columns " + "; ".join(x for x in [
                        f"added: {', '.join(added)}" if added else "", f"removed: {', '.join(removed)}" if removed else ""]
                        if x) + ". Check the numbers that use them.")
        rows.append(dict(base, status=status, data_through=last[:10], days_behind=behind, note=" ".join(notes)))
    if remember_columns:
        conn.commit()
    out = pd.DataFrame(rows)
    out.attrs["latest"] = ref
    return out


def save(conn) -> pd.DataFrame:
    """Run the check after a load and keep the result for the screens and the agents."""
    df = check(conn)
    conn.execute("create table if not exists data_health_meta (latest text, checked_at text)")
    conn.execute("delete from data_health_meta")
    conn.execute("insert into data_health_meta values (?, ?)", (df.attrs.get("latest"), datetime.now().isoformat(timespec="seconds")))
    db.write(conn, df, "data_health")
    conn.commit()
    return df


def latest(conn) -> pd.DataFrame:
    if not db.table_exists(conn, "data_health"):
        return check(conn, remember_columns=False)
    return db.read(conn, "select * from data_health")


def warnings(conn) -> list[str]:
    """Short sentences for banners and the agents: every feed that is late, stale, thin or changed."""
    try:
        df = latest(conn)
    except Exception:
        return []
    out = []
    for _, r in df[df["status"].isin([LATE, STALE, THIN, CHANGED])].iterrows():
        if r["status"] in (LATE, STALE):
            out.append(f"{r['feed']} is {int(r['days_behind'])} day{'s' if r['days_behind'] != 1 else ''} behind "
                       f"(data through {r['data_through']}): recent totals leave it out."
                       if pd.notna(r["days_behind"]) else f"{r['feed']}: {r['note']}")
        else:
            out.append(f"{r['feed']}: {r['note']}")
    return out


def summary(conn) -> dict:
    df = latest(conn)
    counts = df["status"].value_counts().to_dict() if len(df) else {}
    return dict(feeds=len(df), up_to_date=counts.get(OK, 0), problems=int(df["status"].isin([LATE, STALE, THIN, CHANGED]).sum()),
                not_connected=counts.get(MISSING, 0), warnings=warnings(conn))
