"""Company-wide KPIs for the control tower."""
from __future__ import annotations

from .. import db
from ..actions import ensure as _ensure_recs
from ..platform.registry import kpi


def _issues(conn):
    from ..platform import issues
    from ..platform.catalog import active_agents, load_client
    df = issues.list_issues(conn, active_agents(load_client()), include_closed=False)
    return df


@kpi("open_decisions", "Issues needing action", "count", "down")
def open_decisions(conn):
    """Open issues plus actioned ones whose reminder is due (the same count as Needs you on Today)."""
    df = _issues(conn)
    return int(((df["status"] == "open") | df["reminder_due"].astype(bool)).sum()) if len(df) else 0


@kpi("rupees_at_stake", "Rupees at stake in open issues", "inr", "down")
def rupees_at_stake(conn):
    """Estimated impact of open issues (not yet actioned)."""
    df = _issues(conn)
    return float(df.loc[df["status"] == "open", "impact_inr"].fillna(0).sum()) if len(df) else 0.0


@kpi("high_findings", "Critical issues open", "count", "down")
def high_findings(conn):
    """Open issues marked critical (high severity)."""
    df = _issues(conn)
    return int(((df["severity"] == "high") & (df["status"] == "open")).sum()) if len(df) else 0
