"""Customer care and purchasing KPIs."""
from __future__ import annotations

from .. import db
from ..metrics import replenishment
from ..platform.registry import kpi


def _t(conn, sql):
    return conn.execute(sql).fetchone()[0] if db.table_exists(conn, "fact_tickets") else None


@kpi("open_tickets", "Open customer tickets", "count", "down")
def open_tickets(conn):
    return _t(conn, "select count(*) from fact_tickets where is_open = 1")


@kpi("tickets_over_sla", "Open tickets past the reply promise", "count", "down")
def tickets_over_sla(conn):
    return _t(conn, "select coalesce(sum(over_sla), 0) from fact_tickets")


@kpi("wismo_on_stuck_orders", "Customers chasing orders stuck in the warehouse", "count", "down")
def wismo_on_stuck_orders(conn):
    if not db.table_exists(conn, "fact_tickets"):
        return None
    return conn.execute("""select count(distinct t.order_ref) from fact_tickets t join order_xref x
                           on x.order_ref_n = t.order_ref where t.category = 'where_is_my_order'
                           and x.paid_not_dispatched = 1""").fetchone()[0]


@kpi("overdue_pos", "Purchase orders past the promised date", "count", "down")
def overdue_pos(conn):
    return int(len(replenishment.overdue_purchase_orders(conn)))


@kpi("skus_at_risk_before_arrival", "SKUs that run out before a new order lands", "count", "down")
def skus_at_risk_before_arrival(conn):
    from ..platform.catalog import load_client
    p = replenishment.reorder_plan(conn, load_client().policy_for)
    return 0 if p.empty else int(p["at_risk_before_arrival"].sum())
