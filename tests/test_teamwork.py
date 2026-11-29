"""Actions and teamwork: CRM tickets and purchase orders in the demo data, the reorder planner, actions that wait for
approval, agents that know each other, consult each other and hand work over, and the playbooks that run the routine.
Everything is checked against the problems planted in the synthetic data."""
import math
import shutil

import pandas as pd
import pytest

from retail_intel import db
from retail_intel.agent.models import ModelTurn, ScriptedModel, ToolCall, Usage
from retail_intel.agent.orchestrator import Agent
from retail_intel.metrics.customer import complaint_drivers
from retail_intel.metrics.replenishment import overdue_purchase_orders, reorder_plan
from retail_intel.platform import action_engine as ae
from retail_intel.platform import cases
from retail_intel.platform.catalog import active_agents, load_client, load_templates
from retail_intel.platform.playbooks import run_playbooks
from retail_intel.platform.team import META_TOOLS, team_text


@pytest.fixture()
def tdb(world, tmp_path):
    p = tmp_path / "team.db"
    shutil.copy(world["db_path"], p)
    return str(p)


@pytest.fixture(scope="module")
def client():
    return load_client()


# ------------------------------------------------------------------ data
def test_tickets_and_purchase_orders_match_the_planted_truth(tdb, world):
    x = world["truth"]["extras"]
    conn = db.connect(tdb)
    assert conn.execute("select count(*) from fact_tickets").fetchone()[0] == x["tickets"]
    assert conn.execute("select sum(over_sla) from fact_tickets").fetchone()[0] == x["tickets_open_over_sla"]
    od = overdue_purchase_orders(conn)
    assert sorted(od["po_no"]) == x["overdue_pos"]
    fw = od[od["po_no"] == x["overdue_face_wash_po"]].iloc[0]
    assert bool(fw["out_of_stock_now"]) and "Niacinamide Face Wash" in fw["name"]
    d = complaint_drivers(conn)["drivers"].set_index("cause")
    assert d.loc["order stuck in warehouse (paid, not dispatched)", "tickets"] == x["wismo_open_on_stuck"]
    assert d.loc["item out of stock (no order yet)", "tickets"] == x["out_of_stock_queries"]
    assert d.loc["order stuck in warehouse (paid, not dispatched)", "who_can_fix_it"] == "revenue_assurance"
    conn.close()


def test_reorder_plan_follows_the_inventory_policy(tdb, client, world):
    conn = db.connect(tdb)
    plan = reorder_plan(conn, client.policy_for)
    assert len(plan) and plan["reorder_now"].all()
    for _, r in plan.iterrows():
        pol = client.policy_for(r["category"])
        need = r["daily_demand"] * (pol["lead_time_days"] + pol["review_days"] + pol["safety_stock_days"]) \
            - (r["on_hand"] + r["on_order"])
        assert r["order_qty"] % pol["case_pack"] == 0 and r["order_qty"] >= pol["moq_units"]
        assert r["order_qty"] == max(pol["moq_units"], math.ceil(round(need, 6) / pol["case_pack"]) * pol["case_pack"]) \
            or abs(r["order_qty"] - max(pol["moq_units"], math.ceil(need / pol["case_pack"]) * pol["case_pack"])) <= pol["case_pack"]
        assert r["on_hand"] + r["on_order"] <= r["reorder_point"] + 1
    # the out-of-stock face wash is NOT reordered: its late PO already counts as on order (chase the vendor instead)
    assert not plan["name"].str.contains("Niacinamide Face Wash").any()
    # most urgent first
    assert plan["at_risk_before_arrival"].iloc[0] and plan["sales_at_stake_per_day"].iloc[0] >= \
        plan[plan["at_risk_before_arrival"]]["sales_at_stake_per_day"].iloc[-1]
    conn.close()


# ------------------------------------------------------------------ actions
def test_actions_wait_are_idempotent_and_reach_only_the_directory(tdb, client, monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    conn = db.connect(tdb)
    a = ae.propose(conn, client, "revenue_assurance", "handoff_department",
                   {"to": "people:warehouse_lead", "worklist": "stuck_orders", "due_days": 1})
    assert a["status"] == "proposed" and not a["existing"]
    again = ae.propose(conn, client, "revenue_assurance", "handoff_department",
                       {"to": "people:warehouse_lead", "worklist": "stuck_orders", "due_days": 1})
    assert again["id"] == a["id"] and again["existing"]                 # same thing twice = one action
    row = ae.get(conn, a["id"])
    assert row["items"] == conn.execute("select sum(paid_not_dispatched) from order_xref").fetchone()[0]
    assert row["attachment_csv"].count("\n") == row["items"] + 1      # header + every stuck order
    sent = ae.approve(conn, a["id"], "Sanjay", "go")
    assert sent["status"] == "sent" and sent["delivery"] == "outbox"
    assert ae.approve(conn, a["id"], "Sanjay")["sent_at"] == sent["sent_at"]   # approving again sends nothing
    with pytest.raises(ValueError, match="not in the directory"):
        ae.propose(conn, client, "x", "email_team", {"to": "anyone@gmail.com", "subject": "hi"})
    with pytest.raises(ValueError, match="not an overdue"):
        ae.propose(conn, client, "replenishment", "vendor_note", {"po_no": "PO-NOT-REAL"})
    r = ae.propose(conn, client, "margin_control", "email_team", {"to": "people:owner", "subject": "test"})
    assert ae.reject(conn, r["id"], "Sanjay", "no")["status"] == "rejected"
    ev = ae.events(conn, a["id"])
    assert list(ev["event"]) == ["proposed", "approved", "sent"]
    conn.close()


def test_po_file_goes_to_the_purchase_manager_with_policy_quantities(tdb, client):
    conn = db.connect(tdb)
    a = ae.propose(conn, client, "replenishment", "create_po_file", {"vendor_id": "V01"})
    row = ae.get(conn, a["id"])
    assert row["to_key"] == "people:purchase_manager"                  # a draft PO never goes to the vendor directly
    po = pd.read_csv(pd.io.common.StringIO(row["attachment_csv"]))
    plan = reorder_plan(conn, client.policy_for)
    expect = plan[(plan["vendor_id"] == "V01") & plan["at_risk_before_arrival"]]
    assert set(po["master_sku_id"].astype(str)) == set(expect["master_sku_id"].astype(str))
    assert po["order_qty"].sum() == expect["order_qty"].sum()
    conn.close()


class _FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self): pass
    def login(self, u, p): pass
    def send_message(self, m): _FakeSMTP.sent.append(m)


def test_demo_redirect_and_reserved_addresses(tdb, client, monkeypatch):
    monkeypatch.setattr(ae.smtplib, "SMTP", _FakeSMTP)
    conn = db.connect(tdb)
    a = ae.propose(conn, client, "customer_care", "email_team",
                   {"to": "people:cx_lead", "subject": "Complaints", "worklist": "open_complaints"})
    # an email account but no redirect: a reserved demo address stays in the outbox
    r = ae.approve(conn, a["id"], "Sanjay", mailer=ae.Mailer(host="smtp.test"))
    assert r["delivery"] == "outbox" and not _FakeSMTP.sent
    b = ae.propose(conn, client, "customer_care", "email_team", {"to": "people:cx_lead", "subject": "Complaints 2",
                                                                  "worklist": "open_complaints"})
    r = ae.approve(conn, b["id"], "Sanjay", mailer=ae.Mailer(host="smtp.test", sender="me@x.in", redirect_to="me@x.in"))
    m = _FakeSMTP.sent[-1]
    assert r["delivery"] == "emailed (demo redirect)" and m["To"] == "me@x.in" and m["Subject"].startswith("[DEMO for")
    assert any(part.get_filename() for part in m.iter_attachments())
    conn.close()


def test_only_l4_agents_send_low_risk_actions_alone(tdb, client):
    conn = db.connect(tdb)
    low = ae.propose(conn, client, "x", "email_team", {"to": "people:owner", "subject": "a"}, autonomy=4)
    assert low["status"] == "sent"
    med = ae.propose(conn, client, "x", "create_po_file", {"vendor_id": "V01"}, autonomy=4)
    assert med["status"] == "proposed"                                  # medium risk always waits
    assert ae.propose(conn, client, "x", "email_team", {"to": "people:owner", "subject": "b"}, autonomy=3)["status"] == "proposed"
    conn.close()


# ------------------------------------------------------------------ agents know each other
def test_every_agent_knows_the_team_automatically(client):
    team = active_agents(client)
    for me in team:
        text = team_text(team, me)
        assert me.name not in text.split("YOUR TEAM")[1].split("\n- ")[0]
        for other in team:
            if other.id != me.id:
                assert f"(id: {other.id})" in text and other.decisions[0] in text
        assert f"(id: {me.id})" not in text


def _policy(script):
    """Scripted model: script(conv, tools) decides per conversation (parent or consulted colleague)."""
    return ScriptedModel(script)


def test_an_agent_consults_a_colleague_who_uses_its_own_tools(tdb):
    ts = load_templates()

    def script(conv, tools):
        names = [t["name"] for t in tools]
        if "You are the Replenishment planner" in conv.system:          # the consulted colleague
            assert "ask_agent" not in names                             # one level only
            return ModelTurn("The face wash is out of stock; the vendor PO is 5 days late [S1].", [], Usage())
        if not conv.tool_results:
            return ModelTurn("", [ToolCall("c1", "ask_agent", {"agent": "replenishment",
                                                                "question": "When is the Niacinamide Face Wash back?"})], Usage())
        return ModelTurn("Replenishment says the face wash vendor is late, so no date can be promised yet.", [], Usage())

    m = _policy(script)
    r = Agent(tdb, m, template=ts["customer_care"]).ask("When will the Niacinamide Face Wash be back in stock?")
    assert r.consulted == ["replenishment"] and "ask_agent" in r.tools_used
    sub = [c for c in m.conversations if "You are the Replenishment planner" in c.system]
    assert sub and "YOUR TEAM" in sub[0].system
    conn = db.connect(tdb)
    row = conn.execute("select agent, consulted_by from agent_runs where consulted_by is not null").fetchone()
    assert tuple(row) == ("replenishment", "customer_care")              # the colleague's work is logged and linked
    conn.close()


def test_an_agent_hands_over_work_and_the_colleague_sees_it(tdb):
    ts = load_templates()

    def script(conv, tools):
        if "You are the Customer care lead" in conv.system and not conv.tool_results:
            return ModelTurn("", [ToolCall("h1", "hand_over", {
                "agent": "revenue_assurance", "title": "Customers chasing stuck orders",
                "summary": "9 open complaints", "requested": "Get these dispatched", "worklist": "complaints_on_stuck_orders"}),
                ToolCall("h2", "propose_action", {"action": "vendor_note", "po_no": "PO-2611-001"})], Usage())
        return ModelTurn("Done.", [], Usage())

    r = Agent(tdb, _policy(script), template=ts["customer_care"]).ask("Are customers chasing stuck orders?")
    assert len(r.handoffs) == 1 and not r.actions_proposed             # vendor notes are not Customer care's to send
    hand = next(e for e in r.evidence if e["tool"] == "hand_over")
    act = next(e for e in r.evidence if e["tool"] == "propose_action")
    assert hand["ok"] and hand["result"]["items"] > 0 and not act["ok"] and "cannot prepare" in act["result"]["error"]
    seen = []
    m2 = _policy(lambda conv, tools: (seen.append(conv.system), ModelTurn("Noted.", [], Usage()))[1])
    Agent(tdb, m2, template=ts["revenue_assurance"]).ask("What is in my inbox?")
    mine = next(sy for sy in seen if "You are the Revenue assurance" in sy)   # (the router's call is also recorded)
    assert f"Case #{r.handoffs[0]}" in mine and "WORK HANDED TO YOU" in mine


def test_cases_refuse_bad_hand_overs(tdb):
    conn = db.connect(tdb)
    with pytest.raises(ValueError, match="not an active agent"):
        cases.hand_over(conn, "customer_care", "hr_bot", "t", "s", "r", valid_agents=["revenue_assurance"])
    with pytest.raises(ValueError, match="itself"):
        cases.hand_over(conn, "customer_care", "customer_care", "t", "s", "r")
    c = cases.hand_over(conn, "customer_care", "revenue_assurance", "t", "s", "r")
    assert cases.hand_over(conn, "customer_care", "revenue_assurance", "t", "s", "r")["id"] == c["id"]
    assert cases.update(conn, c["id"], "done", "revenue_assurance", "shipped")["status"] == "done"
    conn.close()


# ------------------------------------------------------------------ playbooks: the routine, without the AI
def test_playbooks_run_the_team_routine_once(tdb, client, world):
    conn = db.connect(tdb)
    log = run_playbooks(conn, client, active_agents(client))
    did = set(zip(log["agent"], log["did"]))
    assert ("customer_care", "handed over to revenue_assurance") in did
    assert ("revenue_assurance", "accepted case from customer_care") in did
    assert ("revenue_assurance", "proposed handoff_department") in did
    assert ("replenishment", "handed over to customer_care") in did
    assert ("customer_care", "accepted case from replenishment") in did
    notes = log[log["did"] == "proposed vendor_note"]
    assert len(notes) == len(world["truth"]["extras"]["overdue_pos"])   # one note per late PO
    assert (log["did"] == "proposed create_po_file").sum() >= 1
    assert run_playbooks(conn, client, active_agents(client))["new"].sum() == 0     # safe to run every day
    pending = ae.list_actions(conn, "proposed")
    assert len(pending) == log["did"].str.startswith("proposed").sum()  # nothing sent without approval
    wh = pending[pending["type"] == "handoff_department"].iloc[0]
    assert wh["case_id"] and "customers already complaining" in wh["subject"]
    ae.approve(conn, int(wh["id"]), "Sanjay")
    assert "approved" in " ".join(cases.history(conn, int(wh["case_id"]))["note"])   # the case records the outcome
    conn.close()
