"""Run the playbooks (catalog/playbooks.toml): routine hand-overs and action proposals, without the AI.

Proactive playbooks run first (a work list has items -> hand over / propose), then reactive ones (a colleague handed
me a case -> accept it and act), so a hand-over made in this run is answered in the same run. Every hand-over and
action has a key built from the playbook, the item and the data date: running twice changes nothing.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

import pandas as pd

from ..metrics.common import as_of as _as_of
from . import action_engine, cases
from .catalog import CATALOG_DIR


class _Fmt(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def load_playbooks(path: Path | None = None) -> list[dict]:
    return tomllib.loads(Path(path or CATALOG_DIR / "playbooks.toml").read_text()).get("playbooks", [])


def _fill(value, values: dict):
    if isinstance(value, str):
        return value.format_map(_Fmt(values))
    if isinstance(value, dict):
        return {k: _fill(v, values) for k, v in value.items()}
    return value


def _filter(df: pd.DataFrame, where: dict | None) -> pd.DataFrame:
    for col, val in (where or {}).items():
        if col in df.columns:
            df = df[df[col] == val]
    return df


def _actions(conn, client, pb, agent, rows: pd.DataFrame, values: dict, case_id, day, mailer, log):
    for act in pb.get("actions", []):
        per = act.get("per", "once")
        spec = {k: v for k, v in act.items() if k not in ("type", "per")}
        targets = ([r._asdict() for r in rows.itertuples(index=False)] if per == "item" else
                   [{"vendor_id": v} for v in sorted(rows["vendor_id"].dropna().unique())] if per == "vendor" else [{}])
        for t in targets:
            vals = {**values, **t}
            if "worklist" in spec and "{n}" in str(spec):
                sub, _ = action_engine.worklist_rows(conn, client, spec["worklist"], spec.get("where"))
                vals["n"] = len(sub)
            payload = _fill(spec, vals)
            key = f"pb:{pb['id']}:{act['type']}:{t.get('po_no') or t.get('vendor_id') or ''}:{day}"
            try:
                a = action_engine.propose(conn, client, agent.id, act["type"], payload, case_id=case_id, key=key,
                                          autonomy=agent.autonomy, mailer=mailer)
                log.append(dict(playbook=pb["id"], agent=agent.id, did=f"proposed {act['type']}", ref=f"action #{a['id']}",
                                detail=a["subject"], new=not a["existing"]))
            except ValueError as e:                      # e.g. nothing to reorder from this vendor
                log.append(dict(playbook=pb["id"], agent=agent.id, did=f"skipped {act['type']}", ref="", detail=str(e), new=False))


def run_playbooks(conn, client, agents: list, mailer=None) -> pd.DataFrame:
    active = {a.id: a for a in agents}
    day = _as_of(conn)
    log: list[dict] = []
    pbs = load_playbooks()
    for pb in [p for p in pbs if "when" in p]:                                   # proactive
        agent = active.get(pb["agent"])
        if agent is None:
            continue
        rows, _ = action_engine.worklist_rows(conn, client, pb["when"]["worklist"], pb["when"].get("where"))
        if len(rows) < int(pb["when"].get("min_items", 1)):
            continue
        values = {"n": len(rows), **(rows.iloc[0].to_dict() if len(rows) else {})}
        case_id = None
        h = pb.get("hand_over")
        if h and h["to"] in active:
            items = _filter(rows, h.get("where"))
            if len(items):
                hv = {"n": len(items), **items.iloc[0].to_dict()}
                c = cases.hand_over(conn, agent.id, h["to"], _fill(h["title"], hv), _fill(h.get("summary", ""), hv),
                                    _fill(h["requested"], hv), items=items, worklist=h.get("worklist", ""),
                                    key=f"pb:{pb['id']}:handover:{day}", valid_agents=list(active))
                case_id = c["id"]
                log.append(dict(playbook=pb["id"], agent=agent.id, did=f"handed over to {h['to']}", ref=f"case #{c['id']}",
                                detail=_fill(h["title"], hv), new=not c["existing"]))
        _actions(conn, client, pb, agent, rows, values, case_id, day, mailer, log)
    for pb in [p for p in pbs if "on_case" in p]:                                # reactive: answer a colleague
        agent = active.get(pb["agent"])
        if agent is None:
            continue
        oc = pb["on_case"]
        inbox = cases.list_cases(conn, to_agent=agent.id)
        inbox = inbox[(inbox["from_agent"] == oc["from"]) & (inbox["status"] == "open")
                      & ((inbox["worklist"] == oc["worklist"]) if oc.get("worklist") else True)]
        for _, c in inbox.iterrows():
            cases.update(conn, int(c["id"]), "accepted", agent.id, pb.get("accept_note", "Accepted."))
            log.append(dict(playbook=pb["id"], agent=agent.id, did=f"accepted case from {c['from_agent']}",
                            ref=f"case #{c['id']}", detail=c["title"], new=True))
            values = {"case_id": int(c["id"]), "case_title": c["title"], "case_items": int(c["items"] or 0)}
            _actions(conn, client, pb, agent, pd.DataFrame(), values, int(c["id"]), day, mailer, log)
    return pd.DataFrame(log, columns=["playbook", "agent", "did", "ref", "detail", "new"])
