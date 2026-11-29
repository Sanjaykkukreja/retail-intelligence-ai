"""Permanent storage: what people did survives a restart (the app's database file is wiped on every redeploy).
Runs against a REAL local Postgres (the engine Supabase uses) when one is available; skipped otherwise."""
import shutil

import pytest

from retail_intel import db
from retail_intel.actions import decide, list_recommendations
from retail_intel.agent.orchestrator import Agent
from retail_intel.findings import answer_question
from retail_intel.platform.definitions import change_rule, register, sign_off
from retail_intel.platform.questions import request_promotion
from retail_intel.platform.state import StateStore
from tests import pg_shim

needs_pg = pytest.mark.skipif(not pg_shim.available(), reason="no local Postgres server")


@pytest.fixture()
def store():
    if not pg_shim.available():
        pytest.skip("no local Postgres server")
    name = pg_shim.make_db("ria_test")
    s = StateStore("test", "glowbasket", connect=lambda url: pg_shim.Connection(name))
    s.ensure()
    return s


def fresh(world, tmp_path, name):
    p = tmp_path / name
    shutil.copy(world["db_path"], p)
    return str(p)


@needs_pg
def test_everything_people_did_survives_a_redeploy(world, tmp_path, store):
    p1 = fresh(world, tmp_path, "before.db")
    conn = db.connect(p1)
    r = Agent(p1, None).ask("Which products are out of stock right now?")
    rec_id = int(list_recommendations(conn, "proposed")["id"].iloc[0])
    decide(conn, rec_id, True, "PO raised")
    q = conn.execute("select finding_id from questions where status='open' limit 1").fetchone()[0]
    answer_question(conn, q, "supplier delay")
    change_rule(conn, "dispatch_sla_hours", 36, "Sanjay")
    sign_off(conn, "Net revenue", "Sanjay")
    request_promotion(conn, "Orders by city", "order_list", "add city", "Sanjay")
    sent = store.save(conn)
    assert sent["agent_runs"] == 1 and sent["agent_messages"] == 2 and sent["recommendations"] >= 1
    conn.close()

    # redeploy: a brand-new database built from the same data, nothing people did is in it
    p2 = fresh(world, tmp_path, "after.db")
    c2 = db.connect(p2)
    assert not db.table_exists(c2, "agent_runs")
    restored = StateStore("test", "glowbasket", connect=store._connect).restore(c2)
    assert restored["agent_runs"] == 1 and restored["agent_messages"] == 2
    assert c2.execute("select question from agent_runs").fetchone()[0] == "Which products are out of stock right now?"
    assert tuple(c2.execute("select status, decision_note from recommendations where id=?", (rec_id,)).fetchone()) == ("approved", "PO raised")
    assert c2.execute("select answer from questions where finding_id=?", (q,)).fetchone()[0] == "supplier delay"
    reg = register(c2).set_index("name")
    assert reg.loc["Dispatch promise", "value"] == "36 hours" and reg.loc["Net revenue", "signed_off"].startswith("Sanjay")
    assert c2.execute("select count(*) from question_promotions").fetchone()[0] == 1
    # the conversation continues where it stopped
    from retail_intel.agent import memory
    assert len(memory.history(c2, r.session_id)) == 2
    # new recommendations still get fresh numbers after a restore (auto-numbering intact)
    c2.execute("insert into recommendations (finding_id, status) values ('x:y:z', 'proposed')")
    assert c2.execute("select id from recommendations where finding_id='x:y:z'").fetchone()[0] > rec_id
    c2.close()


@needs_pg
def test_saves_only_what_is_new(world, tmp_path, store):
    p = fresh(world, tmp_path, "inc.db")
    conn = db.connect(p)
    Agent(p, None).ask("How is website conversion trending?")
    assert store.save(conn)["agent_runs"] == 1
    assert store.save(conn)["agent_runs"] == 0                  # nothing new, nothing sent
    Agent(p, None).ask("What is our return rate by category?")
    assert store.save(conn)["agent_runs"] == 1
    conn.close()


@needs_pg
def test_clients_are_kept_apart(world, tmp_path, store):
    p = fresh(world, tmp_path, "a.db")
    conn = db.connect(p)
    Agent(p, None).ask("How is website conversion trending?")
    store.save(conn)
    other = StateStore("test", "acme", connect=store._connect)
    c2 = db.connect(fresh(world, tmp_path, "b.db"))
    assert "agent_runs" not in other.restore(c2)
    assert dict((c, n) for c, n, _ in store.spend())["glowbasket"] in ("1", 1)


@needs_pg
def test_an_outage_does_not_lose_or_duplicate(world, tmp_path, store):
    p = fresh(world, tmp_path, "o.db")
    conn = db.connect(p)
    Agent(p, None).ask("How is website conversion trending?")
    down = StateStore("test", "glowbasket", connect=lambda url: pg_shim.Connection("ria_test", fail=True))
    with pytest.raises(ConnectionError):
        down.save(conn)
    assert down._marks.get("agent_runs", 0) == 0               # nothing marked as saved
    assert store.save(conn)["agent_runs"] == 1                 # sent once the database is back
    store._marks.clear()
    store.save(conn)                                           # sending the same rows again creates no duplicates
    c2 = db.connect(fresh(world, tmp_path, "o2.db"))
    assert StateStore("test", "glowbasket", connect=store._connect).restore(c2)["agent_runs"] == 1


def test_connection_errors_are_explained_without_secrets():
    from retail_intel.platform.state import explain_connection_error
    url = "postgresql://postgres.abcd:Secret123@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
    cases = {'FATAL:  password authentication failed for user "postgres"': "wrong database password",
             "FATAL:  Tenant or user not found": "wrong user or region",
             "could not translate host name \"db.xyz.supabase.co\" to address": "server address",
             "connection to server failed: Network is unreachable": "Direct connection string",
             "connection timeout expired": "did not answer in time"}
    for msg, expect in cases.items():
        out = explain_connection_error(Exception(msg + " " + url))
        assert expect in out and "Secret123" not in out and "postgresql://" not in out


def test_connection_check_finds_common_mistakes():
    from retail_intel.platform.state import diagnose_connection
    good = "postgresql://postgres.abcdefghijkl:Pass123@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres"
    bad = {"postgresql://postgres.abcdefghijkl:[Pass123]@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres": "square brackets",
           good + "\n": "start or end",
           "postgresql://postgres:Pass123@db.abcdefghijkl.supabase.co:5432/postgres": "Supabase pooler",
           good.replace("Pass123", "Pa@ss123"): "exactly one @"}
    for url, expect in bad.items():
        lines = diagnose_connection(url, timeout=0.5)
        assert any(not ok and expect in text for ok, text in lines), (url, lines)
        assert all("Pass123" not in text and "Pa@ss" not in text for _, text in lines)     # never shows the password


@needs_pg
def test_actions_and_hand_overs_survive_a_redeploy(world, tmp_path, store):
    from retail_intel.platform import action_engine as ae, cases
    from retail_intel.platform.catalog import active_agents, load_client
    from retail_intel.platform.playbooks import run_playbooks
    client = load_client()
    conn = db.connect(fresh(world, tmp_path, "act1.db"))
    run_playbooks(conn, client, active_agents(client))
    aid = int(ae.list_actions(conn, "proposed")["id"].iloc[-1])
    ae.approve(conn, aid, "Sanjay")
    n_cases, n_actions = len(cases.list_cases(conn)), len(ae.list_actions(conn))
    store.save(conn)
    conn.close()
    c2 = db.connect(fresh(world, tmp_path, "act2.db"))
    StateStore("test", "glowbasket", connect=store._connect).restore(c2)
    assert len(cases.list_cases(c2)) == n_cases and len(ae.list_actions(c2)) == n_actions
    assert ae.get(c2, aid)["status"] == "sent" and len(ae.events(c2, aid)) == 3
    assert run_playbooks(c2, client, active_agents(client))["new"].sum() == 0   # nothing re-proposed after a restart
