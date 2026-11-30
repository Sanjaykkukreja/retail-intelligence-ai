"""Issues: one thread per problem, and what people did about it.

    Issue    what is wrong, in rupees, owned by one role, tagged with the date it was first seen. It keeps ONE
             identity across days (the daily finding "73 orders stuck" on 23 Nov and "41 orders stuck" on 26 Nov are
             the same issue), and every agent run records its latest numbers, so the trend is one tap away.
    Action   what a person does about it. No approve/reject: the four actions are
                 ask the agent    it looks again and replies on the issue (another role's agent takes the issue over)
                 send to a person any email, with the issue and its data attached
                 remind me        come back to it on a date
                 close            done outside the system, with a note
             The agent may also have PREPARED emails or files; a person sends or discards them.

Buckets
    open      needs action; sits in its role's list
    actioned  someone acted; out of the role's list. Usually carries a reminder to check back (can be removed).
    closed    closed with a note, or cleared on its own (no longer detected)

Every run (refresh): snapshot each issue's numbers; close what is no longer detected; reopen an actioned issue that
got worse (25% more items than when actioned) and a closed one that is still there a week after closing.
"""
from __future__ import annotations

import io
import json
import re
from datetime import date, datetime, timedelta

import pandas as pd

from .. import db

# work list -> the finding type it is about (so the routine's emails land in the same thread as the finding)
WORKLIST_TYPE = {
    "stuck_orders": "paid_not_dispatched", "complaints_on_stuck_orders": "paid_not_dispatched",
    "unapproved_discounts": "discount_leakage", "reorder_at_risk": "low_stock", "reorder_all": "low_stock",
    "unbilled_shipments": "dispatched_not_billed",
}
TYPE_WORKLIST = {"paid_not_dispatched": "stuck_orders", "dispatched_not_billed": "unbilled_shipments",
                 "low_stock": "reorder_at_risk", "discount_leakage": "unapproved_discounts"}
ACTION_WORKLIST = {"create_po_file": "reorder_at_risk", "vendor_note": "overdue_pos", "markdown_offer": "aged_stock_markdowns"}
REMIND_DAYS = {"paid_not_dispatched": 2, "dispatched_not_billed": 3, "stockout": 3, "low_stock": 3, "expiry_risk": 7,
               "discount_leakage": 3, "overdue_pos": 2, "aged_stock_markdowns": 7}
OPEN = ("open",)
ORDER = {"open": 0, "actioned": 1, "closed": 2}
WORSE = 1.25                     # reopen an actioned issue when it has 25% more items than when it was actioned
NEW_ITEMS_REOPEN = (3, 0.2)      # ... or when at least max(3, 20% of what was actioned) NEW items appeared since
CLOSED_RECHECK_DAYS = 7
_DATE = re.compile(r":\d{4}-\d{2}-\d{2}$")


def issue_key_of(finding_id: str | None) -> str | None:
    """The issue a finding belongs to: the finding id without its date, so the same problem keeps one identity."""
    return _DATE.sub("", finding_id) if finding_id else finding_id


def _today() -> str:
    return date.today().isoformat()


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
    have = {r[1] for r in conn.execute("pragma table_info(issue_state)")}
    for col, typ in (("reminder_on", "text"), ("actioned_at", "text"), ("actioned_items", "real"), ("last_action", "text"),
                     ("actioned_on", "text")):
        if col not in have:
            conn.execute(f"alter table issue_state add column {col} {typ}")
    conn.execute("create table if not exists issue_events (key text, ts text, actor text, event text, note text)")
    conn.execute("""create table if not exists issue_snapshots (key text, date text, is_current integer, items real,
                    impact_inr real, primary key (key, date))""")
    conn.execute("""create table if not exists issue_items (key text, item text, first_seen text, last_seen text,
                    primary key (key, item))""")
    conn.execute("create table if not exists issue_numbers (key text primary key, num integer, created_at text)")
    conn.commit()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _event(conn, key: str, actor: str, event: str, note: str = "") -> None:
    conn.execute("insert into issue_events values (?,?,?,?,?)", (key, _now(), actor, event, note))


def _state_set(conn, key: str, **vals) -> None:
    ensure(conn)
    if conn.execute("select 1 from issue_state where key = ?", (key,)).fetchone() is None:
        conn.execute("insert into issue_state (key) values (?)", (key,))
    for k, v in vals.items():
        conn.execute(f"update issue_state set {k} = ? where key = ?", (v, key))
    conn.execute("update issue_state set updated_at = ? where key = ?", (_now(), key))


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
            return issue_key_of(f)
    if wl in WORKLIST_TYPE:
        f = _finding_for_type(conn, WORKLIST_TYPE[wl])
        if f:
            return issue_key_of(f)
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


# ------------------------------------------------------------------------------------------------ numbers
def ref(num, prefix: str = "") -> str:
    """The short reference people use for an issue in emails and conversations: GB-12."""
    if num is None or (isinstance(num, float) and pd.isna(num)):
        return ""
    return f"{prefix}-{int(num)}" if prefix else f"#{int(num)}"


def prefix_of(client) -> str:
    """The client's issue prefix: ref_prefix in its settings, else the first two letters of its id."""
    p = (getattr(client, "ref_prefix", "") or "").strip().upper()
    return p or "".join(c for c in str(getattr(client, "id", "") or "") if c.isalnum())[:2].upper()


def _numbers(conn, keys_first_seen: list[tuple[str, str]]) -> dict:
    """Give every issue a number the first time it is listed, oldest first. A number never changes and is never
    reused, so an email or a note that says GB-12 always means the same issue, even after it closes and reopens."""
    have = {k: int(n) for k, n in conn.execute("select key, num from issue_numbers") if n is not None}
    new = sorted({k: s for k, s in keys_first_seen if k not in have}.items(), key=lambda x: (x[1] or "9999", x[0]))
    if new:
        nxt = max(have.values(), default=0) + 1
        for k, _ in new:
            conn.execute("insert into issue_numbers (key, num, created_at) values (?,?,?)", (k, nxt, _now()))
            have[k] = nxt
            nxt += 1
        conn.commit()
    return have


def key_for_ref(conn, text: str) -> str | None:
    """The issue a reference points to ("GB-12", "gb 12", "#12", "12"), or None."""
    ensure(conn)
    m = re.search(r"(\d+)\s*$", (text or "").strip())
    if not m:
        return None
    r = conn.execute("select key from issue_numbers where num = ?", (int(m.group(1)),)).fetchone()
    return r[0] if r else None


# ------------------------------------------------------------------------------------------------ the list
def _normalise(conn) -> None:
    """Older rows filed under a dated finding id move to the issue's stable key."""
    for t in ("actions", "cases"):
        for k in [r[0] for r in conn.execute(f"select distinct issue_key from {t} where issue_key is not null")]:
            if issue_key_of(k) != k:
                conn.execute(f"update {t} set issue_key = ? where issue_key = ?", (issue_key_of(k), k))
    for t in ("issue_state", "issue_events"):
        for k in [r[0] for r in conn.execute(f"select distinct key from {t}")]:
            nk = issue_key_of(k)
            if nk != k:
                if t == "issue_state" and conn.execute("select 1 from issue_state where key = ?", (nk,)).fetchone():
                    conn.execute("delete from issue_state where key = ?", (k,))
                else:
                    conn.execute(f"update {t} set key = ? where key = ?", (nk, k))
    conn.commit()


def _current_keys(conn) -> set[str]:
    """Issues whose problem is still there. A stockout finding stays 'current' for a while after stock is back (it
    still reports the sales lost), so for stockouts the problem is only there while it is ongoing."""
    if not db.table_exists(conn, "findings"):
        return set()
    out = set()
    for fid, typ, ongoing in conn.execute("select id, type, ongoing from findings where is_current = 1"):
        if typ == "stockout" and not ongoing:
            continue
        out.add(issue_key_of(fid))
    return out


def list_issues(conn, agents, include_closed: bool = True) -> pd.DataFrame:
    """One row per issue: title, owner role, rupees, first seen, bucket (open / actioned / closed), reminder,
    latest numbers, what the agent prepared."""
    from ..actions import ensure as ensure_recs
    from .catalog import owner_agent
    ensure(conn)
    ensure_recs(conn)
    backfill_links(conn)
    _normalise(conn)
    names = {t.id: t.name for t in agents}
    recs = db.read(conn, """select id, finding_id, type, severity, title, action, est_impact_inr, status, created_at,
                            decided_at, decided_by from recommendations""")
    recs["key"] = recs["finding_id"].map(issue_key_of)
    acts = db.read(conn, "select id, issue_key, agent, status, subject, created_at from actions")
    cs = db.read(conn, "select id, issue_key, from_agent, to_agent, status, title, created_at, updated_at from cases")
    state = db.read(conn, "select * from issue_state").set_index("key")
    snaps = db.read(conn, "select * from issue_snapshots order by date")
    current = _current_keys(conn)
    today = _today()
    keys = list(dict.fromkeys(list(recs["key"]) + [k for k in pd.concat([acts["issue_key"], cs["issue_key"]]).dropna()]))
    rows = []
    for key in keys:
        rr = recs[recs["key"] == key].sort_values("id")
        r = rr.iloc[-1] if len(rr) else None
        a = acts[acts["issue_key"] == key]
        c = cs[cs["issue_key"] == key]
        st = state.loc[key] if key in state.index else None
        sn = snaps[snaps["key"] == key]
        owner = (st["owner"] if st is not None and isinstance(st["owner"], str) and st["owner"] else
                 owner_agent(r["type"], agents) if r is not None else
                 c.sort_values("id").iloc[-1]["to_agent"] if len(c) else a.iloc[0]["agent"])
        prepared = int((a["status"] == "proposed").sum())
        # bucket: what people did wins; otherwise derive from older decisions; otherwise open
        if st is not None and st["status"] in ("open", "actioned", "closed"):
            status = st["status"]
        elif r is not None and r["status"] == "expired" and not prepared:
            status = "closed"
        elif r is not None and r["status"] == "done":
            status = "closed"
        elif r is not None and r["status"] in ("approved", "rejected") and not prepared:
            status = "actioned" if r["status"] == "approved" else "closed"
        elif r is None and not prepared and ((a["status"] == "sent").any() or len(c)):
            status = "actioned"
        else:
            status = "open"
        reminder = st["reminder_on"] if st is not None and isinstance(st.get("reminder_on"), str) else None
        due = bool(status == "actioned" and reminder and reminder <= today)
        if r is not None:
            title = r["title"]
        elif len(a) > 1 and key.startswith("wl:"):
            from .registry import WORKLISTS, load_plugins
            load_plugins()
            wl = key[3:]
            title = (WORKLISTS.get(wl)["label"] if wl in WORKLISTS.names() else wl) + f" ({len(a)})"
        else:
            title = c.sort_values("id").iloc[0]["title"] if len(c) else a.sort_values("id").iloc[0]["subject"]
        seen = [m.group(0)[1:] for f in rr["finding_id"] for m in [_DATE.search(f)] if m] + \
               [str(x)[:10] for x in list(a["created_at"]) + list(c["created_at"]) if isinstance(x, str)]
        last = sn.iloc[-1] if len(sn) else None
        if status == "open":
            nxt = "Needs action" + (f" · the agent prepared {prepared}" if prepared else "")
        elif status == "actioned":
            nxt = ("Reminder due: check back" if due else f"Check back on {reminder}" if reminder else "Actioned, no reminder")
        else:
            nxt = (st["note"] if st is not None and isinstance(st["note"], str) and st["note"] else "Closed")
        ch = item_changes(conn, key) if len(sn) else {}
        if status == "actioned" and ch.get("new_since_action"):
            nxt = f"{ch['new_since_action']} new since you acted · " + nxt
        rows.append(dict(key=key, title=title, type=r["type"] if r is not None else key.split(":")[1],
                         new_last_run=ch.get("new_last_run", 0), cleared_last_run=ch.get("cleared_last_run", 0),
                         new_since_action=ch.get("new_since_action"), still_from_before=ch.get("still_from_before"),
                         oldest_item=ch.get("oldest"),
                         owner=owner, owner_name=names.get(owner, owner),
                         severity=r["severity"] if r is not None else "medium",
                         impact_inr=float(r["est_impact_inr"]) if r is not None and pd.notna(r["est_impact_inr"]) else None,
                         status=status, reminder_on=reminder, reminder_due=due, next_step=nxt, prepared=prepared,
                         first_seen=min(seen) if seen else "", detected_now=(key in current) if r is not None else None,
                         latest_items=float(last["items"]) if last is not None and pd.notna(last["items"]) else None,
                         latest_date=last["date"] if last is not None else None,
                         actioned_items=float(st["actioned_items"]) if st is not None and pd.notna(st.get("actioned_items")) else None,
                         last_action=st["last_action"] if st is not None and isinstance(st.get("last_action"), str) else "",
                         rec_id=int(r["id"]) if r is not None else None, source="finding" if r is not None else "routine"))
    nums = _numbers(conn, [(r["key"], r["first_seen"]) for r in rows])
    for r in rows:
        r["num"] = nums.get(r["key"])
    cols = ["key", "num", "title", "type", "owner", "owner_name", "severity", "impact_inr", "status", "reminder_on",
            "reminder_due", "next_step", "prepared", "first_seen", "detected_now", "latest_items", "latest_date",
            "actioned_items", "last_action", "rec_id", "source", "new_last_run", "cleared_last_run",
            "new_since_action", "still_from_before", "oldest_item"]
    df = pd.DataFrame(rows, columns=cols)
    df["critical"] = df["severity"] == "high"
    if not include_closed:
        df = df[df["status"] != "closed"]
    if df.empty:
        return df.reset_index(drop=True)
    df["_o"] = df["status"].map(ORDER)
    return df.sort_values(["_o", "reminder_due", "critical", "impact_inr"], ascending=[True, False, False, False],
                          na_position="last").drop(columns="_o").reset_index(drop=True)


def counts(conn, agents) -> dict:
    df = list_issues(conn, agents)
    n = lambda m: int(m.sum()) if len(df) else 0
    return dict(open=n(df["status"] == "open"), actioned=n(df["status"] == "actioned"),
                reminder_due=n(df["reminder_due"].astype(bool)) if len(df) else 0, closed=n(df["status"] == "closed"))


# ------------------------------------------------------------------------------------------------ one issue
def _item_ids(rows: pd.DataFrame, wl_key: str | None) -> list[str]:
    if rows is None or rows.empty:
        return []
    col = wl_key if wl_key and wl_key in rows.columns else rows.columns[0]
    return [str(x) for x in rows[col].dropna().unique()]


def _wl_of(key: str) -> str | None:
    return key[3:] if key.startswith("wl:") else TYPE_WORKLIST.get(key.split(":")[0])


def item_changes(conn, key: str) -> dict:
    """What moved inside an issue: new and cleared items at the last run, and since it was actioned."""
    ensure(conn)
    dates = [r[0] for r in conn.execute("select date from issue_snapshots where key = ? order by date", (key,))]
    if not dates:
        return {}
    last = dates[-1]
    prev = dates[-2] if len(dates) > 1 else None
    it = db.read(conn, "select * from issue_items where key = ?", (key,))
    if it.empty:
        return {}
    cur = it[it["last_seen"] == last]
    st = conn.execute("select actioned_on from issue_state where key = ?", (key,)).fetchone()
    acted = st[0] if st and st[0] else None
    out = dict(now=len(cur), last_run=last, previous_run=prev,
               new_last_run=int((cur["first_seen"] == last).sum()) if prev else 0,
               cleared_last_run=int((it["last_seen"] == prev).sum()) if prev else 0,
               oldest=cur["first_seen"].min() if len(cur) else None)
    if acted:
        before = it[it["first_seen"] <= acted]
        out.update(actioned_on=acted, new_since_action=int((cur["first_seen"] > acted).sum()),
                   still_from_before=int((cur["first_seen"] <= acted).sum()),
                   cleared_since_action=int((before["last_seen"] < last).sum()))
    return out


def data_rows(conn, client, key: str, with_age: bool = False) -> pd.DataFrame:
    """The current rows behind an issue (the stuck orders, the late POs, the SKUs), for one-tap review and download."""
    from .action_engine import worklist_rows
    from .registry import WORKLISTS, load_plugins
    load_plugins()
    typ = key.split(":")[0]
    wl = key[3:] if key.startswith("wl:") else TYPE_WORKLIST.get(typ)
    if wl and wl in WORKLISTS.names():
        try:
            df, spec = worklist_rows(conn, client, wl)
        except Exception:
            return pd.DataFrame()
        if with_age and len(df):
            col = spec.get("key") if spec.get("key") in df.columns else df.columns[0]
            seen = dict(conn.execute("select item, first_seen from issue_items where key = ?", (key,)).fetchall())
            last = conn.execute("select max(date) from issue_snapshots where key = ?", (key,)).fetchone()[0]
            df = df.copy()
            df.insert(0, "first_seen", df[col].astype(str).map(seen))
            df.insert(0, "new", df["first_seen"].eq(last) & (len(set(seen.values())) > 1))
            df = df.sort_values("first_seen", na_position="last").reset_index(drop=True)
        return df
    if typ == "channel_margin":                                 # the channel's P&L month by month
        from ..metrics import pnl
        from ..metrics.common import as_of, shift
        t = as_of(conn)
        ch = key.split(":", 1)[1]
        c = pnl.components(conn, shift(t, -180), t, client)
        c = c[c["channel"] == ch]
        if len(c):
            c = c.assign(gross_margin=c["net"] - c["cogs"],
                         cost_to_serve=c["commission"] + c["shipping"] + c["payment"] + c["packaging"])
            c["cm2"] = c["gross_margin"] - c["cost_to_serve"] - c["marketing"]
            c["roas"] = (c["net"] / c["marketing"].where(c["marketing"] > 0)).round(2)
            c["cm2_pct"] = (100 * c["cm2"] / c["net"]).round(1)
            c = c.round({"net": 0, "gross_margin": 0, "cost_to_serve": 0, "marketing": 0, "cm2": 0})
            return c[["month", "net", "gross_margin", "cost_to_serve", "marketing", "roas", "cm2", "cm2_pct"]].rename(
                columns={"net": "net_revenue"}).reset_index(drop=True)
    if db.table_exists(conn, "findings"):
        f = db.read(conn, "select evidence_json from findings where id like ? order by is_current desc, id desc limit 1",
                    (key + "%",))
        if len(f):
            try:
                ev = json.loads(f.iloc[0]["evidence_json"] or "{}")
                return pd.DataFrame([{k: v for k, v in ev.items() if not isinstance(v, (list, dict))}])
            except Exception:
                pass
    return pd.DataFrame()


def get(conn, key: str, agents) -> dict:
    """Everything about one issue: the finding, what the agent suggests, prepared actions, snapshots, history."""
    from . import ledger
    df = list_issues(conn, agents)
    row = df[df["key"] == key]
    if row.empty:
        raise ValueError(f"no issue {key}")
    head = row.iloc[0].to_dict()
    recs = db.read(conn, "select * from recommendations")
    rec = recs[recs["finding_id"].map(issue_key_of) == key].sort_values("id")
    finding = db.read(conn, "select * from findings where id like ? order by is_current desc, id desc limit 1",
                      (key + "%",)) if db.table_exists(conn, "findings") else pd.DataFrame()
    q = pd.DataFrame()
    if db.table_exists(conn, "questions") and len(rec):
        q = db.read(conn, "select * from questions where finding_id = ?", (rec.iloc[-1]["finding_id"],))
    acts = db.read(conn, "select * from actions where issue_key = ? order by id desc", (key,))
    cs = db.read(conn, "select * from cases where issue_key = ? order by id", (key,))
    hist = [dict(ts=e["ts"], actor=e["actor"], event=e["event"], note=e["note"])
            for _, e in db.read(conn, "select * from issue_events where key = ?", (key,)).iterrows()]
    if len(rec):
        hist.append(dict(ts=rec.iloc[0]["created_at"], actor="system", event="first seen", note=rec.iloc[0]["title"]))
    for aid in acts["id"]:
        for _, e in db.read(conn, "select * from action_events where action_id = ?", (int(aid),)).iterrows():
            hist.append(dict(ts=e["ts"], actor=e["actor"], event=f"prepared action #{aid} {e['event']}", note=e["note"]))
    for cid in cs["id"]:
        for _, e in db.read(conn, "select * from case_events where case_id = ?", (int(cid),)).iterrows():
            hist.append(dict(ts=e["ts"], actor=e["actor"], event=f"hand-over #{cid} {e['event']}", note=e["note"]))
    hist = pd.DataFrame(hist, columns=["ts", "actor", "event", "note"]).sort_values("ts", ascending=False)
    ledger.ensure(conn)
    refs = [f"rec:{int(i)}" for i in rec["id"]] + [f"action:{int(i)}" for i in acts["id"]]
    results = ledger.review(conn)
    results = results[results["key"].isin(refs)] if len(results) else results
    snaps = db.read(conn, "select date, is_current, items, impact_inr from issue_snapshots where key = ? order by date",
                    (key,))
    return dict(issue=head, rec=rec.iloc[-1].to_dict() if len(rec) else None,
                finding=finding.iloc[0].to_dict() if len(finding) else None,
                question=q.iloc[0].to_dict() if len(q) else None,
                prepared=acts[acts["status"] == "proposed"], sent=acts[acts["status"] != "proposed"],
                handovers=cs, history=hist, results=results, snapshots=snaps)


# ------------------------------------------------------------------------------------------------ actions
def _mark_actioned(conn, key: str, by: str, what: str, reminder_on: str | None, agents=None) -> None:
    """Move an issue to Actioned, remember its size at that moment (to spot it getting worse) and the reminder."""
    from ..actions import decide
    items = conn.execute("select items from issue_snapshots where key = ? order by date desc limit 1", (key,)).fetchone()
    from ..metrics.common import as_of
    _state_set(conn, key, status="actioned", actioned_at=_now(), actioned_items=items[0] if items else None,
               actioned_on=as_of(conn), last_action=what, reminder_on=reminder_on, updated_by=by, note=None)
    recs = db.read(conn, "select id, finding_id, status from recommendations where status = 'proposed'")
    for _, r in recs[recs["finding_id"].map(issue_key_of) == key].iterrows():
        decide(conn, int(r["id"]), True, f"actioned: {what}", by=by)          # books the expected result (ledger)
    conn.commit()


def default_reminder(key: str) -> str:
    typ = key[3:] if key.startswith("wl:") else key.split(":")[0]
    return (date.today() + timedelta(days=REMIND_DAYS.get(typ, 3))).isoformat()


def record_agent_reply(conn, key: str, agent_id: str, question: str, reply: str, by: str, agents) -> None:
    """Ask the agent: its reply is kept on the issue. Asking another role's agent hands the issue to that role."""
    head = next((r for _, r in list_issues(conn, agents).iterrows() if r["key"] == key), None)
    if head is not None and agent_id != head["owner"]:
        forward(conn, key, agent_id, by, question, agents)
    _event(conn, key, by, "asked the agent", f"{agent_id}: {question}")
    _event(conn, key, agent_id, "agent replied", reply)
    _state_set(conn, key, last_action=f"asked {agent_id}", updated_by=by)
    conn.commit()


def send_to_person(conn, client, key: str, to_email: str, to_name: str, message: str, by: str, agents,
                   attach: bool = True, reminder_on: str | None = None, mailer=None) -> dict:
    """Email anyone about the issue (a person types the address, so any address is allowed), with its data."""
    from .action_engine import Mailer, ensure as ensure_actions, to_csv
    to_email = (to_email or "").strip()
    if "@" not in to_email or "." not in to_email.split("@")[-1] or " " in to_email:
        raise ValueError("enter a full email address")
    head = get(conn, key, agents)["issue"]
    rows = data_rows(conn, client, key) if attach else pd.DataFrame()
    rf = ref(head.get("num"), prefix_of(client))
    a = dict(to_name=to_name or to_email, to_email=to_email,
             subject=f"[{client.name}] " + (f"{rf} · " if rf else "") + head["title"],
             body=message + f"\n\nIssue {rf + ', ' if rf else ''}first seen {head['first_seen']}" +
             (f"; {len(rows)} rows attached." if len(rows) else ".") + f"\nSent by {by} from Retail Intelligence.",
             attachment_name=f"{key.replace(':', '_')}.csv" if len(rows) else "",
             attachment_csv=to_csv(rows) if len(rows) else "")
    try:
        delivery, result = (mailer or Mailer.from_env()).send(a)
        status = "sent"
    except Exception as e:
        delivery, result, status = "failed", f"{type(e).__name__}: {e}", "failed"
    ensure_actions(conn)
    cur = conn.execute("""insert into actions (key, created_at, agent, type, title, to_key, to_name, to_email, subject,
                          body, attachment_name, attachment_csv, items, payload, status, decided_by, decided_at, sent_at,
                          delivery, result, issue_key) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (f"person:{key}:{_now()}", _now(), "owner", "person_note", a["subject"], "typed", a["to_name"],
                        to_email, a["subject"], a["body"], a["attachment_name"], a["attachment_csv"], len(rows), "{}",
                        status, by, _now(), _now(), delivery, result, key))
    _event(conn, key, by, "sent to a person", f"{a['to_name']} <{to_email}>: {delivery}")
    if status == "sent":
        _mark_actioned(conn, key, by, f"sent to {to_email}", reminder_on)
    conn.commit()
    return dict(id=cur.lastrowid, status=status, delivery=delivery, result=result)


def send_prepared(conn, key: str, action_id: int, by: str, reminder_on: str | None = None, mailer=None) -> dict:
    """Send what the agent prepared (email, PO file, vendor note): the issue moves to Actioned."""
    from .action_engine import approve
    out = approve(conn, int(action_id), by, "sent from the issue", mailer)
    _event(conn, key, by, "sent the agent's prepared action", f"#{action_id}: {out['subject']}")
    if out["status"] == "sent":
        _mark_actioned(conn, key, by, f"sent prepared #{action_id}", reminder_on or default_reminder(key))
    conn.commit()
    return out


def discard_prepared(conn, key: str, action_id: int, by: str, note: str = "") -> None:
    from .action_engine import reject
    reject(conn, int(action_id), by, note or "discarded")
    _event(conn, key, by, "discarded the agent's prepared action", f"#{action_id}")
    conn.commit()


def remind(conn, key: str, on: str | None, by: str, note: str = "") -> None:
    """Set (or with on=None remove) the check-back reminder. Setting one on an open issue moves it to Actioned."""
    ensure(conn)
    st = conn.execute("select status from issue_state where key = ?", (key,)).fetchone()
    if on and (st is None or st[0] != "actioned"):              # from open or closed: becomes actioned with a reminder
        _mark_actioned(conn, key, by, "reminder set" if not st or st[0] != "closed" else "reopened with a reminder", on)
    else:
        _state_set(conn, key, reminder_on=on, updated_by=by)
    _event(conn, key, by, "reminder set" if on else "reminder removed", (f"check back on {on}" if on else "") +
           (f" · {note}" if note else ""))
    conn.commit()


def close(conn, key: str, note: str, by: str) -> None:
    """Close with a note (e.g. handled outside the system)."""
    from ..actions import mark_done
    if not (note or "").strip():
        raise ValueError("add a short note: what happened")
    st = conn.execute("select status from issue_state where key = ?", (key,)).fetchone()
    if st and st[0] == "closed":
        raise ValueError("this issue is already closed")
    _mark_actioned(conn, key, by, "closed", None)
    _state_set(conn, key, status="closed", note=note.strip(), reminder_on=None, updated_by=by)
    recs = db.read(conn, "select id, finding_id from recommendations where status = 'approved'")
    for _, r in recs[recs["finding_id"].map(issue_key_of) == key].iterrows():
        mark_done(conn, int(r["id"]), note)
    _event(conn, key, by, "closed", note.strip())
    conn.commit()


def reopen(conn, key: str, by: str, why: str = "") -> None:
    _state_set(conn, key, status="open", reminder_on=None, updated_by=by, note=None)
    _event(conn, key, by, "reopened", why)
    conn.commit()


def forward(conn, key: str, to_agent: str, by: str, note: str, agents) -> dict:
    """Hand the issue to another role: it lands in that role's list and its agent's inbox."""
    from . import cases
    valid = [t.id for t in agents]
    if to_agent not in valid:
        raise ValueError(f"unknown role '{to_agent}'")
    head = get(conn, key, agents)["issue"]
    if head["owner"] == to_agent:
        raise ValueError("the issue is already with that role")
    c = cases.hand_over(conn, head["owner"], to_agent, head["title"], f"Handed over by {by}." + (f" {note}" if note else ""),
                        note or "Please take this over.", worklist="", key=f"fwd:{key}:{to_agent}:{_now()}",
                        valid_agents=valid)
    conn.execute("update cases set issue_key = ? where id = ?", (key, int(c["id"])))
    _state_set(conn, key, owner=to_agent, updated_by=by)
    _event(conn, key, by, "handed over", f"to {to_agent}" + (f": {note}" if note else ""))
    conn.commit()
    return dict(key=key, owner=to_agent, case_id=int(c["id"]))


# ------------------------------------------------------------------------------------------------ every run
def refresh(conn, client, agents, data_date: str | None = None) -> dict:
    """After each agent run: record every issue's numbers; close what is gone; reopen what got worse or stayed."""
    from ..metrics.common import as_of
    ensure(conn)
    day = data_date or as_of(conn)
    df = list_issues(conn, agents)
    current = _current_keys(conn)
    out = dict(snapshots=0, auto_closed=0, reopened=0)
    for _, r in df.iterrows():
        key = r["key"]
        rows = data_rows(conn, client, key) if (key.startswith("wl:") or key.split(":")[0] in TYPE_WORKLIST) else None
        items = float(len(rows)) if rows is not None else None
        if rows is not None:                                          # track each item: when first seen, last seen
            from .registry import WORKLISTS
            wl = _wl_of(key)
            wl_key = WORKLISTS.get(wl).get("key") if wl and wl in WORKLISTS.names() else None
            for item in _item_ids(rows, wl_key):
                conn.execute("""insert into issue_items values (?,?,?,?) on conflict(key, item)
                                do update set last_seen = excluded.last_seen""", (key, item, day, day))
        here = (key in current) if r["source"] == "finding" else bool(items)
        conn.execute("insert or replace into issue_snapshots values (?,?,?,?,?)",
                     (key, day, int(here), items, r["impact_inr"]))
        out["snapshots"] += 1
        if r["status"] in ("open", "actioned") and not here and r["source"] == "finding":
            why = (f"Back in stock by {day}" if key.startswith("stockout:") else f"No longer detected on {day}")
            _state_set(conn, key, status="closed", note=why, reminder_on=None, updated_by="system")
            _event(conn, key, "system", "closed", why)
            out["auto_closed"] += 1
        elif r["status"] == "actioned" and here and items:
            ch = item_changes(conn, key)
            base = r["actioned_items"] or 0
            new = ch.get("new_since_action", 0)
            if new and new >= max(NEW_ITEMS_REOPEN[0], NEW_ITEMS_REOPEN[1] * base):
                reopen(conn, key, "system", f"{new} new since it was actioned on {ch['actioned_on']}; "
                                            f"{ch.get('still_from_before', 0)} of the earlier ones still there")
                out["reopened"] += 1
            elif base and items >= WORSE * base:
                reopen(conn, key, "system", f"got worse: {base:.0f} when actioned, {items:.0f} on {day}")
                out["reopened"] += 1
        elif r["status"] == "closed" and here:
            st = conn.execute("select updated_at, updated_by from issue_state where key = ?", (key,)).fetchone()
            if st and st[1] != "system" and st[0] and \
                    datetime.now() - datetime.fromisoformat(st[0]) >= timedelta(days=CLOSED_RECHECK_DAYS):
                reopen(conn, key, "system", f"still detected {CLOSED_RECHECK_DAYS} days after it was closed")
                out["reopened"] += 1
            elif st and st[1] == "system":
                reopen(conn, key, "system", f"detected again on {day}")
                out["reopened"] += 1
    conn.commit()
    return out


ACTION_EVENTS = {"sent to a person": "Sent to a person", "sent the agent's prepared action": "Sent what the agent prepared",
                 "reminder set": "Reminder set", "closed": "Closed", "asked the agent": "Asked the agent",
                 "handed over": "Handed to another role", "reopened": "Reopened",
                 "discarded the agent's prepared action": "Discarded a prepared action"}


def actions_taken(conn, agents, days: int = 7) -> dict:
    """What people did on issues in the last N days: per issue, the actions, who, when, the expected effect and when
    the result can be judged (the decisions ledger books the expected effect when an issue is actioned)."""
    from . import ledger
    ensure(conn)
    cut = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    ev = db.read(conn, "select * from issue_events where ts >= ? order by ts desc", (cut,))
    ev = ev[ev["event"].isin(ACTION_EVENTS) & (ev["actor"] != "system")]
    if len(ev):                                    # the same action repeated within a minute counts once
        ev = ev.assign(_m=ev["ts"].str[:16]).drop_duplicates(["key", "event", "actor", "note", "_m"]).drop(columns="_m")
    df = list_issues(conn, agents).set_index("key")
    led = ledger.review(conn)
    recs = db.read(conn, "select id, finding_id from recommendations")
    acts = db.read(conn, "select id, issue_key from actions")
    rows = []
    for key, g in ev.groupby("key", sort=False):
        refs = [f"rec:{int(i)}" for i in recs[recs["finding_id"].map(issue_key_of) == key]["id"]] + \
               [f"action:{int(i)}" for i in acts[acts["issue_key"] == key]["id"]]
        lr = led[led["key"].isin(refs)] if len(led) else led
        head = df.loc[key] if key in df.index else None
        rows.append(dict(key=key, title=head["title"] if head is not None else key,
                         owner_name=head["owner_name"] if head is not None else "",
                         status=head["status"] if head is not None else "", critical=bool(head["critical"]) if head is not None else False,
                         actions=[(r["ts"], r["actor"], ACTION_EVENTS[r["event"]], r["note"]) for _, r in g.iterrows()],
                         expected_inr=float(lr["expected_inr"].fillna(0).max()) if len(lr) else None,
                         expected_text=lr.iloc[0]["expected_text"] if len(lr) else "",
                         kpi_label=lr.iloc[0]["kpi_label"] if len(lr) else "", review_on=lr["review_on"].min() if len(lr) else None,
                         result=lr.iloc[0]["status"] if len(lr) else "", latest_items=head["latest_items"] if head is not None else None,
                         actioned_items=head["actioned_items"] if head is not None else None))
    today = date.today().isoformat()
    soon = (date.today() + timedelta(days=7)).isoformat()
    out = pd.DataFrame(rows)
    return dict(days=days, issues=len(out), actions=len(ev),
                closed=int((ev["event"] == "closed").sum()),
                expected_inr=float(out["expected_inr"].fillna(0).sum()) if len(out) else 0.0,
                due_soon=int(sum(1 for r in rows if r["review_on"] and r["review_on"] <= soon)) if rows else 0,
                by_type=ev["event"].map(ACTION_EVENTS).value_counts().to_dict(), rows=out)
