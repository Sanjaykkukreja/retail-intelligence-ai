"""Issues: one thread per problem, so a person sees ONE thing, not four.

    Issue     what is wrong, in rupees, owned by one role (a finding from the checks, or work an agent's routine
              raised, e.g. "6 purchase orders are late")
    Decision  the owner's call on the issue: approve the proposed fix, reject it, forward the issue to another role,
              dismiss it, or mark it resolved
    Action    what goes out after approval: an email, a PO file, a vendor note, a markdown, a hand-off. Actions live
              INSIDE their issue.

Under the hood nothing is duplicated: findings, recommendations, actions and hand-over cases stay where they are, and
each action and case carries the key of the issue it belongs to. This module derives the thread, its owner, status and
next step, and records what people do to the issue as a whole (forward, dismiss, resolve) in issue_events.

Status, in the order a person cares about:
    waiting for you   a fix or an action needs approval
    in progress       approved / sent / handed over, result not yet in
    new               raised, nothing proposed yet
    resolved          fixed, or the problem disappeared        dismissed   decided not to act
"""
from __future__ import annotations

import json
from datetime import datetime

import pandas as pd

from .. import db

# work list -> the finding type it is about (so the routine's emails land in the same thread as the finding)
WORKLIST_TYPE = {
    "stuck_orders": "paid_not_dispatched", "complaints_on_stuck_orders": "paid_not_dispatched",
    "unapproved_discounts": "discount_leakage", "reorder_at_risk": "low_stock", "reorder_all": "low_stock",
    "unbilled_shipments": "dispatched_not_billed",
}
ACTION_WORKLIST = {"create_po_file": "reorder_at_risk", "vendor_note": "overdue_pos", "markdown_offer": "aged_stock_markdowns"}
OPEN = ("waiting for you", "in progress", "new")
ORDER = {"waiting for you": 0, "in progress": 1, "new": 2, "resolved": 3, "dismissed": 4}


# ------------------------------------------------------------------------------------------------ storage
def ensure(conn) -> None:
    from . import action_engine, cases
    action_engine.ensure(conn)
    cases.ensure(conn)
    for t in ("actions", "cases"):
        if "issue_key" not in {r[1] for r in conn.execute(f"pragma table_info({t})")}:
            conn.execute(f"alter table {t} add column issue_key text")
    conn.execute("""create table if not exists issue_state (key text primary key, owner text, status text, note text,
                    updated_by text, updated_at text)""")
    conn.execute("create table if not exists issue_events (key text, ts text, actor text, event text, note text)")
    conn.commit()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _event(conn, key: str, actor: str, event: str, note: str = "") -> None:
    conn.execute("insert into issue_events values (?,?,?,?,?)", (key, _now(), actor, event, note))


# ------------------------------------------------------------------------------------------------ linking
def _finding_for_type(conn, ftype: str) -> str | None:
    r = conn.execute("""select finding_id from recommendations where type = ? and status != 'expired'
                        order by case when finding_id like '%:all:%' then 0 else 1 end, id desc limit 1""", (ftype,)).fetchone()
    return r[0] if r else None


def _finding_for_sku(conn, ftype: str, sku) -> str | None:
    r = conn.execute("select finding_id from recommendations where type = ? and finding_id like ? and status != 'expired' "
                     "order by id desc limit 1", (ftype, f"{ftype}:{sku}:%")).fetchone()
    return r[0] if r else None


def link_key(conn, action_type: str | None = None, payload: dict | None = None, worklist: str | None = None,
             case_id: int | None = None, items_json: str | None = None) -> str:
    """The issue an action or a hand-over belongs to: the matching finding when there is one, else its work list."""
    from ..actions import ensure as ensure_recs
    ensure_recs(conn)
    payload = payload or {}
    wl = worklist or payload.get("worklist") or ACTION_WORKLIST.get(action_type or "", "")
    if case_id and wl != "overdue_pos":              # a vendor note is about its own PO, not the case it came with
        r = conn.execute("select issue_key from cases where id = ?", (int(case_id),)).fetchone()
        if r and r[0]:
            return r[0]
    if wl == "overdue_pos":                                    # a late PO for an item that is out of stock = that stockout
        po = payload.get("po_no")
        sku = None
        if po and db.table_exists(conn, "fact_purchase_orders"):
            r = conn.execute("select master_sku_id from fact_purchase_orders where po_no = ? limit 1", (po,)).fetchone()
            sku = r[0] if r else None
        elif items_json:
            try:
                rows = json.loads(items_json)
                sku = rows[0].get("master_sku_id") if rows else None
            except Exception:
                sku = None
        f = _finding_for_sku(conn, "stockout", sku) if sku is not None else None
        if f:
            return f
    if wl in WORKLIST_TYPE:
        f = _finding_for_type(conn, WORKLIST_TYPE[wl])
        if f:
            return f
    return f"wl:{wl or action_type or 'other'}"


def backfill_links(conn) -> int:
    """Give every action and hand-over its issue (rows from before issues existed)."""
    ensure(conn)
    n = 0
    for _, c in db.read(conn, "select id, worklist, items_json from cases where issue_key is null").iterrows():
        conn.execute("update cases set issue_key = ? where id = ?",
                     (link_key(conn, worklist=c["worklist"], items_json=c["items_json"]), int(c["id"])))
        n += 1
    for _, a in db.read(conn, "select id, type, payload, case_id from actions where issue_key is null").iterrows():
        payload = json.loads(a["payload"] or "{}")
        cid = int(a["case_id"]) if pd.notna(a["case_id"]) and a["case_id"] else None
        conn.execute("update actions set issue_key = ? where id = ?", (link_key(conn, a["type"], payload, case_id=cid), int(a["id"])))
        n += 1
    conn.commit()
    return n


# ------------------------------------------------------------------------------------------------ the list
def list_issues(conn, agents, include_closed: bool = True) -> pd.DataFrame:
    """One row per issue: key, title, owner, rupees, status, next step, how many items wait for approval."""
    from ..actions import ensure as ensure_recs
    from .catalog import owner_agent
    ensure(conn)
    ensure_recs(conn)
    backfill_links(conn)
    names = {t.id: t.name for t in agents}
    recs = db.read(conn, """select r.id, r.finding_id, r.type, r.severity, r.title, r.action, r.est_impact_inr, r.status,
                            r.created_at, r.decided_at from recommendations r""")
    acts = db.read(conn, "select id, issue_key, agent, status, subject, created_at from actions")
    cs = db.read(conn, "select id, issue_key, from_agent, to_agent, status, title, created_at, updated_at from cases")
    state = db.read(conn, "select * from issue_state").set_index("key")
    keys = list(recs["finding_id"]) + [k for k in pd.concat([acts["issue_key"], cs["issue_key"]]).dropna().unique()
                                       if k not in set(recs["finding_id"])]
    rows = []
    for key in keys:
        r = recs[recs["finding_id"] == key]
        r = r.iloc[0] if len(r) else None
        a = acts[acts["issue_key"] == key]
        c = cs[cs["issue_key"] == key]
        st = state.loc[key] if key in state.index else None
        if r is None and a.empty and c.empty:
            continue
        # owner: forwarded > the finding's role > whoever holds the hand-over > whoever prepared the action
        owner = (st["owner"] if st is not None and st["owner"] else
                 owner_agent(r["type"], agents) if r is not None else
                 c.sort_values("id").iloc[-1]["to_agent"] if len(c) else a.iloc[0]["agent"])
        pending_actions = int((a["status"] == "proposed").sum())
        rec_status = r["status"] if r is not None else None
        if st is not None and st["status"] in ("resolved", "dismissed"):
            status = st["status"]
        elif rec_status == "expired":
            status = "resolved"
        elif rec_status == "rejected" and not pending_actions:
            status = "dismissed"
        elif rec_status == "done" and not pending_actions:
            status = "resolved"
        elif rec_status == "proposed" or pending_actions:
            status = "waiting for you"
        elif rec_status == "approved" or (a["status"] == "sent").any() or c["status"].isin(["open", "accepted"]).any():
            status = "in progress"
        else:
            status = "new"
        pending = pending_actions + (1 if rec_status == "proposed" else 0)
        if status == "waiting for you":
            parts = (["approve the proposed fix"] if rec_status == "proposed" else []) + \
                    ([f"approve {pending_actions} prepared action{'s' if pending_actions > 1 else ''}"] if pending_actions else [])
            nxt = " and ".join(parts).capitalize()
        elif status == "in progress":
            nxt = f"With {names.get(owner, owner)}"
        else:
            nxt = ""
        if r is not None:
            title = r["title"]
        elif len(a) > 1 and key.startswith("wl:"):                   # several actions on one work list: name the list
            from .registry import WORKLISTS, load_plugins
            load_plugins()
            wl = key[3:]
            title = (WORKLISTS.get(wl)["label"] if wl in WORKLISTS.names() else wl) + f" ({len(a)})"
        else:
            title = c.sort_values("id").iloc[0]["title"] if len(c) else a.sort_values("id").iloc[0]["subject"]
        times = [x for x in [r["created_at"] if r is not None else None, r["decided_at"] if r is not None else None,
                             *a["created_at"], *c["updated_at"], st["updated_at"] if st is not None else None] if isinstance(x, str) and x]
        rows.append(dict(key=key, title=title, type=r["type"] if r is not None else key.split(":")[1],
                         owner=owner, owner_name=names.get(owner, owner), severity=r["severity"] if r is not None else "medium",
                         impact_inr=float(r["est_impact_inr"]) if r is not None and pd.notna(r["est_impact_inr"]) else None,
                         status=status, next_step=nxt, pending=pending, actions=len(a), handovers=len(c),
                         rec_id=int(r["id"]) if r is not None else None, updated=max(times) if times else "",
                         source="finding" if r is not None else "routine"))
    df = pd.DataFrame(rows, columns=["key", "title", "type", "owner", "owner_name", "severity", "impact_inr", "status",
                                     "next_step", "pending", "actions", "handovers", "rec_id", "updated", "source"])
    if df.empty:
        df["critical"] = pd.Series(dtype=bool)
    if not include_closed:
        df = df[df["status"].isin(OPEN)]
    if df.empty:
        return df
    df["critical"] = df["severity"] == "high"
    df["_o"] = df["status"].map(ORDER)
    return df.sort_values(["_o", "critical", "impact_inr"], ascending=[True, False, False],
                          na_position="last").drop(columns="_o").reset_index(drop=True)


def counts(conn, agents) -> dict:
    df = list_issues(conn, agents)
    vc = df["status"].value_counts() if len(df) else pd.Series(dtype=int)
    return {s: int(vc.get(s, 0)) for s in ORDER}


# ------------------------------------------------------------------------------------------------ one issue
def get(conn, key: str, agents) -> dict:
    """Everything about one issue: the finding, the proposed fix, its question, actions, hand-overs, history, results."""
    from . import ledger
    df = list_issues(conn, agents)
    row = df[df["key"] == key]
    if row.empty:
        raise ValueError(f"no issue {key}")
    head = row.iloc[0].to_dict()
    rec = db.read(conn, "select * from recommendations where finding_id = ?", (key,))
    finding = db.read(conn, "select * from findings where id = ?", (key,)) if db.table_exists(conn, "findings") else pd.DataFrame()
    q = db.read(conn, "select * from questions where finding_id = ?", (key,)) if db.table_exists(conn, "questions") else pd.DataFrame()
    acts = db.read(conn, "select * from actions where issue_key = ? order by id desc", (key,))
    cs = db.read(conn, "select * from cases where issue_key = ? order by id", (key,))
    hist = [dict(ts=e["ts"], actor=e["actor"], event=e["event"], note=e["note"])
            for _, e in db.read(conn, "select * from issue_events where key = ?", (key,)).iterrows()]
    if len(rec):
        r = rec.iloc[0]
        hist.append(dict(ts=r["created_at"], actor="system", event="raised", note=r["title"]))
        if r["decided_at"]:
            hist.append(dict(ts=r["decided_at"], actor=r.get("decided_by") or "owner", event=f"fix {r['status']}",
                             note=r["decision_note"] or ""))
    for aid in acts["id"]:
        for _, e in db.read(conn, "select * from action_events where action_id = ?", (int(aid),)).iterrows():
            hist.append(dict(ts=e["ts"], actor=e["actor"], event=f"action #{aid} {e['event']}", note=e["note"]))
    for cid in cs["id"]:
        for _, e in db.read(conn, "select * from case_events where case_id = ?", (int(cid),)).iterrows():
            hist.append(dict(ts=e["ts"], actor=e["actor"], event=f"hand-over #{cid} {e['event']}", note=e["note"]))
    hist = pd.DataFrame(hist, columns=["ts", "actor", "event", "note"]).sort_values("ts", ascending=False)
    ledger.ensure(conn)
    refs = [f"rec:{int(i)}" for i in rec["id"]] + [f"action:{int(i)}" for i in acts["id"]]
    results = ledger.review(conn)
    results = results[results["key"].isin(refs)] if len(results) else results
    return dict(issue=head, rec=rec.iloc[0].to_dict() if len(rec) else None,
                finding=finding.iloc[0].to_dict() if len(finding) else None,
                question=q.iloc[0].to_dict() if len(q) else None, actions=acts, handovers=cs, history=hist,
                results=results)


def forward(conn, key: str, to_agent: str, by: str, note: str, agents) -> dict:
    """Move an issue to another role: it shows in that role's inbox (as a hand-over its agent reads) and list."""
    from . import cases
    valid = [t.id for t in agents]
    if to_agent not in valid:
        raise ValueError(f"unknown role '{to_agent}'")
    head = get(conn, key, agents)["issue"]
    if head["owner"] == to_agent:
        raise ValueError("the issue is already with that role")
    c = cases.hand_over(conn, head["owner"], to_agent, head["title"], f"Forwarded by {by}." + (f" {note}" if note else ""),
                        note or "Please take this over.", worklist="", key=f"fwd:{key}:{to_agent}:{_now()}",
                        valid_agents=valid)
    conn.execute("update cases set issue_key = ? where id = ?", (key, int(c["id"])))
    conn.execute("""insert into issue_state (key, owner, status, note, updated_by, updated_at) values (?,?,?,?,?,?)
                    on conflict(key) do update set owner = excluded.owner, note = excluded.note,
                    updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                 (key, to_agent, None, note, by, _now()))
    _event(conn, key, by, "forwarded", f"to {to_agent}" + (f": {note}" if note else ""))
    conn.commit()
    return dict(key=key, owner=to_agent, case_id=int(c["id"]))


def set_status(conn, key: str, status: str | None, by: str, note: str = "") -> None:
    """Close an issue (resolved / dismissed) or reopen it (None)."""
    if status not in ("resolved", "dismissed", None):
        raise ValueError("status must be resolved, dismissed or None")
    ensure(conn)
    conn.execute("""insert into issue_state (key, owner, status, note, updated_by, updated_at) values (?,?,?,?,?,?)
                    on conflict(key) do update set status = excluded.status, note = excluded.note,
                    updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                 (key, None, status, note, by, _now()))
    _event(conn, key, by, status or "reopened", note)
    conn.commit()
