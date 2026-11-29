"""Decisions ledger: what was approved, what it was expected to do, and when the result can fairly be judged.

Results take time (a PO lands in three weeks, a markdown runs 30 days), so the ledger does not pretend to measure on
day one. At approval it records:
    the KPI the decision should move, its value that day (baseline), the expected effect in rupees, and a review date
    (the earliest day the result means something, by decision type).
The review then shows each decision as: waiting for new data | too early (judge on <date>, change so far) |
improved | no change | worse. The weekly summary answers: what did we approve, what lift did we expect, what is due.

All dates are DATA dates (the day the numbers run to), so a frozen demo honestly shows "waiting for new data".
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta

import pandas as pd

from .. import db
from .registry import KPIS, load_plugins

# recommendation type -> (KPI it should move, days before judging)
REC_RULES = {
    "stockout": ("stockout_lost_sales", 14), "low_stock": ("stockout_lost_sales", 14),
    "expiry_risk": ("expiry_value_at_risk", 30), "discount_leakage": ("unapproved_discount_cost_28d", 7),
    "paid_not_dispatched": ("paid_not_dispatched_value", 3), "dispatched_not_billed": ("dispatched_not_billed", 7),
    "return_reason": ("refunds_28d", 28),
}
# action type (and work list for emails) -> (KPI, days before judging)
ACTION_RULES = {
    "markdown_offer": ("aged_stock_value", 30), "create_po_file": ("stockout_lost_sales", 21),
    "vendor_note": ("overdue_pos", 5), "handoff_department": ("paid_not_dispatched_value", 3),
    "email_team:unapproved_discounts": ("unapproved_discount_cost_28d", 7),
    "email_team:complaints_on_stuck_orders": ("wismo_on_stuck_orders", 3),
    "email_team:open_complaints": ("tickets_over_sla", 3),
}
TOLERANCE = 0.05            # changes under 5% of the baseline count as "no change"


def ensure(conn) -> None:
    conn.execute("""create table if not exists decisions_ledger (
        key text primary key, source text, ref_id integer, agent text, title text, approved_at text, data_as_of text,
        kpi text, kpi_label text, better text, baseline real, expected_inr real, expected_text text, review_on text)""")
    conn.commit()


def _as_of(conn) -> str:
    from ..metrics.common import as_of
    return as_of(conn)


def _kpi_now(conn, name):
    load_plugins()
    k = KPIS.get(name)
    try:
        v = k.value(conn)
        return None if v is None else float(v)
    except Exception:
        return None


def _csv(a: dict) -> pd.DataFrame:
    if not a.get("attachment_csv"):
        return pd.DataFrame()
    return pd.read_csv(io.StringIO(a["attachment_csv"]), dtype={"master_sku_id": str})


def _expect_action(conn, client, a: dict) -> tuple[str, int, float | None, str]:
    """KPI, review days, expected rupees, expected effect in words, for an approved action."""
    payload = json.loads(a.get("payload") or "{}")
    rule = f"{a['type']}:{payload.get('worklist', '')}" if a["type"] == "email_team" else a["type"]
    kpi, days = ACTION_RULES.get(rule, (None, 14))
    df = _csv(a)
    exp, text = None, ""
    if a["type"] == "markdown_offer" and "cash_released_at_cost" in df:
        exp = float(df["cash_released_at_cost"].sum())
        text = f"release about Rs {exp:,.0f} of cash from aged stock in {days} days"
    elif a["type"] == "create_po_file" and len(df):
        from .action_engine import worklist_rows
        plan, _ = worklist_rows(conn, client, "reorder_all")
        per_day = float(plan[plan["master_sku_id"].astype(str).isin(df["master_sku_id"].astype(str))]
                        ["sales_at_stake_per_day"].sum()) if len(plan) else 0.0
        exp = per_day * 7
        text = f"keep {len(df)} SKUs selling once stock lands: about Rs {per_day:,.0f} of sales a day protected"
    elif rule == "email_team:unapproved_discounts" and "shortfall_vs_target_inr" in df:
        exp = float(df["shortfall_vs_target_inr"].sum())
        text = f"stop about Rs {exp:,.0f} of margin loss per 28 days"
    elif a["type"] == "handoff_department":
        val = next((c for c in ("value_ex_gst", "value", "order_value", "taxable_value", "amount") if c in df), None)
        exp = float(df[val].sum()) if val else None
        text = f"get {int(a.get('items') or len(df))} stuck items moving" + (f" (Rs {exp:,.0f})" if exp else "")
    elif a["type"] == "vendor_note":
        text = "a dispatch date from the vendor and the PO delivered"
    else:
        n = int(a.get("items") or 0)
        text = (f"{n} customers answered within the reply promise" if rule.startswith("email_team:") and "complaint" in rule
                else f"{n} items handled" if n else "see the action")
    return kpi, days, exp, text


def record(conn, client, source: str, row: dict, agent: str = "") -> None:
    """Called at approval. source = 'rec' (a recommendation row) or 'action' (an actions row). Safe to call twice."""
    ensure(conn)
    key = f"{source}:{int(row['id'])}"
    if conn.execute("select 1 from decisions_ledger where key = ?", (key,)).fetchone():
        return
    day = _as_of(conn)
    if source == "rec" and not agent:
        from .catalog import active_agents, owner_agent
        agent = owner_agent(row.get("type", ""), active_agents(client)) or ""
    if source == "rec":
        kpi, days = REC_RULES.get(row.get("type"), (None, 14))
        exp = float(row["est_impact_inr"]) if row.get("est_impact_inr") is not None and pd.notna(row.get("est_impact_inr")) else None
        text = row.get("action") or ""
        title = row.get("title", "")
    else:
        kpi, days, exp, text = _expect_action(conn, client, row)
        title, agent = row.get("subject", ""), row.get("agent", agent)
    load_plugins()
    spec = KPIS.get(kpi) if kpi and kpi in KPIS.names() else None
    conn.execute("insert into decisions_ledger values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (key, source, int(row["id"]), agent, title, datetime.now().isoformat(timespec="seconds"), day,
                  kpi, spec.label if spec else "", spec.better if spec else "", _kpi_now(conn, kpi) if spec else None,
                  exp, text, (date.fromisoformat(day) + timedelta(days=days)).isoformat()))
    conn.commit()


def backfill(conn, client, agents) -> int:
    """Approved decisions from before the ledger existed (baseline unknown: recorded as of today)."""
    from ..actions import ensure as ensure_recs
    from . import action_engine as ae
    from .dashboards import recommendations_by_agent
    ensure(conn)
    ensure_recs(conn)
    n = 0
    recs = recommendations_by_agent(conn, agents)
    full = db.read(conn, "select id, type, title, action, est_impact_inr, status from recommendations")
    for _, r in full[full["status"].isin(["approved", "done"])].iterrows():
        before = conn.execute("select count(*) from decisions_ledger").fetchone()[0]
        record(conn, client, "rec", r.to_dict(), agent=str(recs.set_index("id")["agent"].get(r["id"]) or ""))
        n += conn.execute("select count(*) from decisions_ledger").fetchone()[0] - before
    for _, a in ae.list_actions(conn, "sent").iterrows():
        before = conn.execute("select count(*) from decisions_ledger").fetchone()[0]
        record(conn, client, "action", a.to_dict())
        n += conn.execute("select count(*) from decisions_ledger").fetchone()[0] - before
    return n


def review(conn, since_days: int | None = None) -> pd.DataFrame:
    """Every recorded decision with its status today."""
    ensure(conn)
    df = db.read(conn, "select * from decisions_ledger order by approved_at desc")
    if since_days is not None and len(df):
        cut = (datetime.now() - timedelta(days=since_days)).isoformat()
        df = df[df["approved_at"] >= cut]
    if df.empty:
        return df.assign(now=None, change=None, status=None)
    today = _as_of(conn)
    nows = {k: _kpi_now(conn, k) for k in df["kpi"].dropna().unique()}
    rows = []
    for _, r in df.iterrows():
        now = nows.get(r["kpi"])
        base = r["baseline"]
        change = None if now is None or base is None or pd.isna(base) else now - float(base)
        if not r["kpi"]:
            status = "no KPI to measure: check by hand"
        elif today <= r["data_as_of"]:
            status = "waiting for new data"
        elif today < r["review_on"]:
            status = f"too early: judge on {r['review_on']}"
        elif change is None:
            status = "cannot measure"
        else:
            small = abs(change) <= TOLERANCE * max(abs(float(base)), 1.0)
            good = (change < 0) if r["better"] == "down" else (change > 0)
            status = "no change" if small else ("improved" if good else "worse")
        rows.append({**r.to_dict(), "now": now, "change": change, "status": status})
    return pd.DataFrame(rows)


def summary(conn, days: int = 7) -> dict:
    """What we approved in the last N days, the lift we expected, and which results fall due in the next 7 days."""
    df = review(conn, days)
    allr = review(conn)
    today = _as_of(conn)
    soon = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
    due = allr[(allr["review_on"] > today) & (allr["review_on"] <= soon)] if len(allr) else allr
    judged = allr[allr["status"].isin(["improved", "no change", "worse"])] if len(allr) else allr
    return dict(days=days, approved=len(df), expected_inr=float(df["expected_inr"].fillna(0).sum()) if len(df) else 0.0,
                by_agent=(df.groupby("agent").agg(decisions=("key", "size"), expected_inr=("expected_inr", "sum"))
                          .reset_index() if len(df) else pd.DataFrame()),
                due_next_7_days=len(due), improved=int((judged["status"] == "improved").sum()) if len(judged) else 0,
                judged=len(judged), rows=df)


def record_safely(conn, source: str, row_id: int) -> None:
    """Hook for the approval paths: never lets a ledger problem block an approval."""
    try:
        from .catalog import load_client
        table = "recommendations" if source == "rec" else "actions"
        r = db.read(conn, f"select * from {table} where id = ?", (int(row_id),))
        if len(r):
            record(conn, load_client(), source, r.iloc[0].to_dict())
    except Exception:
        pass
