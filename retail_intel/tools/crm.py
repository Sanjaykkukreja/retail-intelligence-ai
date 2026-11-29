"""Customer care (CRM) tools."""
from __future__ import annotations

from ..metrics import customer
from ..platform.registry import tool

D = {"type": "string", "description": "ISO date, YYYY-MM-DD"}


@tool("ticket_list", "Customer complaint tickets from the CRM: filter by status (open, closed, all), category "
      "(where_is_my_order, delivery_failed, damaged_product, wrong_shade, refund_pending, product_query, "
      "out_of_stock_query), over the reply promise only, and period; list them or group by category, channel, status "
      "or created_date.",
      {"status": {"type": "string", "enum": ["open", "closed", "all"]}, "category": {"type": "string"},
       "over_sla_only": {"type": "boolean"}, "start": D, "end": D,
       "group_by": {"type": "string", "enum": ["category", "channel", "status", "created_date"]}, "limit": {"type": "integer"}})
def ticket_list(conn, status="open", category=None, over_sla_only=False, start=None, end=None, group_by=None, limit=25):
    return customer.ticket_list(conn, status, category, over_sla_only, start, end, group_by, limit)


@tool("complaint_drivers", "WHY customers are complaining: each ticket joined to its order's real state in billing and "
      "the warehouse (stuck in warehouse, delivery failed, refund pending, product issue, out of stock), with which "
      "agent can fix each cause and the stuck order numbers.",
      {"status": {"type": "string", "enum": ["open", "closed", "all"]}})
def complaint_drivers(conn, status="open"):
    return customer.complaint_drivers(conn, status)
