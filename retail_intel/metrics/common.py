"""Shared helpers for the metric functions. Metrics are plain, tested Python: the AI never does the arithmetic."""
from __future__ import annotations

from datetime import date, timedelta

from .. import db
from ..config import DEFAULT_CONTEXT


def context(conn) -> dict[str, float]:
    """Owner-editable business rules (margin target, thresholds). Falls back to defaults."""
    out = dict(DEFAULT_CONTEXT)
    if db.table_exists(conn, "business_context"):
        for k, v in conn.execute("select key, value from business_context"):
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


_MEMO: dict = {}


def data_memo(conn, key: tuple, fn):
    """Remember a slow result until the data or the business rules change (a new pipeline run, a rule edit).
    For results several screens need on the same page (order-to-cash gaps, stockout runs, all website orders)."""
    try:
        path = conn.execute("pragma database_list").fetchone()[2]
        run = conn.execute("select max(run_at) from pipeline_runs").fetchone()[0] if db.table_exists(conn, "pipeline_runs") else None
        rules = tuple(sorted(context(conn).items()))
    except Exception:
        return fn()
    if not path:                                  # in-memory database: nothing stable to key on
        return fn()
    k = (path, run, rules) + tuple(key)
    if k not in _MEMO:
        if len(_MEMO) > 64:
            _MEMO.clear()
        _MEMO[k] = fn()
    v = _MEMO[k]
    return v.copy() if hasattr(v, "copy") else v


def as_of(conn) -> str:
    return conn.execute("select max(date) from fact_inventory_daily").fetchone()[0]


def shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()
