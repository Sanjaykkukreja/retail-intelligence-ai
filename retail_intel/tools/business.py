"""P&L, channel economics and customer tools (owner, finance and growth questions)."""
from __future__ import annotations

from ..metrics import customers, pnl
from ..platform.registry import tool

D = {"type": "string", "description": "ISO date, YYYY-MM-DD"}


def _client():
    from ..platform.catalog import load_client
    return load_client()


@tool("pnl_statement", "Profit and loss for a period from gross sales to EBITDA: discounts, returns, net revenue, "
      "COGS, gross margin, channel commission and fees, shipping, payment gateway and COD, packaging, contribution "
      "margin 1, marketing, contribution margin 2, fixed costs, EBITDA. Columns by month or by channel (website, "
      "Amazon, Nykaa, Flipkart, quick commerce), with each line as % of net revenue. Costs are negative. Channel rates "
      "are typical assumptions until the client's contracts are entered.",
      {"start": D, "end": D, "by": {"type": "string", "enum": ["month", "channel"]}}, ["start", "end"])
def pnl_statement(conn, start, end, by="month"):
    s = pnl.statement(conn, start, end, by, _client())
    return s.round(0).reset_index() if len(s) else s


@tool("pnl_summary", "Headline P&L for a period: net revenue, gross margin, CM1, marketing, CM2, fixed costs and "
      "EBITDA in rupees and % of net revenue, plus return on ad spend.", {"start": D, "end": D}, ["start", "end"])
def pnl_summary(conn, start, end):
    return pnl.summary(conn, start, end, _client())


@tool("channel_economics", "Per sales channel: net revenue, share, orders, average order value, gross margin %, cost "
      "to serve % (commission, shipping, gateway, packaging), CM1 %, marketing, ROAS and CM2 %. Shows which channels "
      "make money after the cost of selling there.", {"start": D, "end": D}, ["start", "end"])
def channel_economics(conn, start, end):
    return pnl.channel_economics(conn, start, end, _client())


@tool("pnl_monthly_trend", "Per month: net revenue and gross margin %, CM1 %, CM2 % and EBITDA %.",
      {"start": D, "end": D}, ["start", "end"])
def pnl_monthly_trend(conn, start, end):
    return pnl.monthly_trend(conn, start, end, _client())


@tool("customer_summary", "Website customers in a period: customers who ordered, new vs returning, repeat order rate, "
      "orders and revenue per customer, and the share of all customers who ordered twice or more. Marketplaces do "
      "not share shopper identities, so these are website customers.", {"start": D, "end": D}, ["start", "end"])
def customer_summary(conn, start, end):
    return customers.summary(conn, start, end)


@tool("customers_monthly", "Per month: active, new and returning website customers, orders, repeat order %, revenue "
      "from new vs returning customers, average order value.")
def customers_monthly(conn):
    return customers.monthly(conn)


@tool("customer_cohorts", "Retention by cohort: each month's new website customers and the share who ordered again "
      "1, 2, 3 and 6 months later.")
def customer_cohorts(conn):
    return customers.cohorts(conn)


@tool("website_funnel_monthly", "Website funnel per month (GA4-style): sessions, product views, add to cart, "
      "checkouts, orders, and view-to-cart, cart-to-checkout, checkout-to-order and session conversion rates.")
def website_funnel_monthly(conn):
    return customers.funnel_monthly(conn)


@tool("kpi_scorecard", "Every business KPI for a period against the period before (Sales, Profit, Channels, Customers, "
      "Website, Operations, Right now), each with its agreed definition, whether the client has signed that "
      "definition off, and its owner. Use these names and definitions when quoting a KPI.",
      {"period": {"type": "string", "enum": ["Last 28 days", "Month to date", "Last full month", "Last 3 full months",
                                              "Last 12 months"]},
       "group": {"type": "string", "description": "optional: only this group"}}, ["period"])
def kpi_scorecard(conn, period="Last 28 days", group=None):
    from ..metrics import scorecard as sc
    from ..metrics.common import as_of
    from ..platform.definitions import kpi_approvals
    df = sc.compute(conn, as_of(conn), period, client=_client())
    if group:
        df = df[df["group"].str.lower() == group.lower()]
    cat, appr = sc.by_name(), kpi_approvals(conn)
    out = df.assign(definition=df["name"].map(lambda k: cat[k].definition),
                    definition_agreed=df["name"].map(lambda k: appr.get(k) or "not yet agreed"))
    return dict(period=period, start=df.attrs.get("start"), end=df.attrs.get("end"),
                compared_with=f"{df.attrs.get('prev_start')} to {df.attrs.get('prev_end')}",
                kpis=out[["group", "kpi", "this_period", "previous_period", "change", "definition", "definition_agreed"]])


@tool("decide_this_week", "Open issues as ranked decisions: what to do, its effect over the next 30 days on profit and "
      "on cash (negative cash = uses cash), and how each effect was sized, including assumptions.")
def decide_this_week(conn):
    from ..platform import decide
    from ..platform.catalog import active_agents
    d = decide.this_week(conn, active_agents(_client()), 0)
    return d[["rank", "decision", "owner_name", "profit", "cash", "how", "key"]] if len(d) else d


@tool("data_health", "Is each data feed fresh, complete and the expected shape? Status per feed (up to date, late, "
      "stale, thin, columns changed, not connected), data-through date, days behind and what it means.")
def data_health_tool(conn):
    from ..platform import data_health
    return data_health.latest(conn)
